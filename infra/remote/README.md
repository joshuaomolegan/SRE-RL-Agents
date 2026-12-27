# Running incidents on a cloud VM

Everything runs on one disposable Ubuntu 24.04 VM: Docker, the kind cluster,
the responder's `oncall` container, the load generator and the grader. Your
laptop only runs `terraform`, `ssh` and `rsync`.

Why a VM, not just a remote Docker host:
- it frees local RAM and disk (incident 1 needs ~3 GiB RAM and ~4 GiB of disk)
- CLAUDE.md requires untrusted agents to run on a disposable VM, because
  kind is not a security boundary
- the VM is destroyed after use, so nothing persists between agent runs

## Status

**Azure: tested** on 2026-12-26/27 (`Standard_D4s_v7`, NVMe, `eastus`,
existing resource group): `up`, `wait`, `sync`, `run`, `pull`, `down` all
worked, and the full inc-001 validation ran there in about 6 h (~$1.20).
The VM's managed identity has **no role**: the service principal could not
create role assignments, so idle self-deallocation does not work. Always run
`down` / `terraform destroy`.
**AWS: not yet applied.** Only `terraform validate` and `fmt` have run.

## Size and cost

Default: 4 vCPU / 16 GiB / 60 GiB disk (`m7i.xlarge` on AWS, `Standard_D4s_v5`
on Azure). Incident 1 needs about 2 CPU / 3 GiB. The headroom is for
incidents 2 and 3 (multi-node kind, API server load). Both cost roughly $0.20 per
hour on demand in most regions; check the current price for your region. Run
`down` when finished: a forgotten VM costs ~$150/month.

Expected wall-clock time for the incident 1 definition-of-done validation:
about 2 h for the 20 reproduction runs plus 5 h for the 9 full scenarios (standard profile).

## Prerequisites (on your machine)

- Terraform >= 1.6 (you have 1.14.8)
- An SSH key pair (`ssh-keygen -t ed25519` if you have none)
- **AWS:** the AWS CLI with credentials (`aws configure` or SSO), or the usual
  `AWS_*` environment variables
- **Azure:** service-principal credentials in `ARM_CLIENT_ID`, `ARM_CLIENT_SECRET`,
  `ARM_TENANT_ID`, `ARM_SUBSCRIPTION_ID`, and an existing resource group
  `sre-lab-rg` (Terraform reads it and does not create or delete it). The
  principal needs rights to create role assignments on the VM (Owner or User
  Access Administrator) for the self-deallocate identity. The subscription must be
  registered for the `Microsoft.Network` and `Microsoft.Compute` resource providers
  (`az provider register --namespace Microsoft.Network --wait`, same for Compute);
  a fresh subscription is not, and apply fails with `MissingSubscriptionRegistration`.

## Finding a VM size this subscription can use

`az vm list-skus` returned empty or partial lists for our subscription, so don't trust it.
Ask the REST API, and look for sizes with no `Location` restriction:

```bash
az rest --method get \
  --url "https://management.azure.com/subscriptions/$ARM_SUBSCRIPTION_ID/providers/Microsoft.Compute/skus?api-version=2021-07-01&\$filter=location eq 'westeurope'" \
  --query "value[?resourceType=='virtualMachines' && !(restrictions[?type=='Location'])].name" -o tsv | grep -E '^Standard_D4'
```

This shows what the subscription is *allowed* to use. Azure has no API for live capacity;
`SkuNotAvailable ... Capacity Restrictions` appears only when the VM is created.
On 2026-12-26 our subscription could not use any size in uksouth or ukwest.

## Steps

```bash
cd infra/remote
cp terraform/aws/terraform.tfvars.example terraform/aws/terraform.tfvars   # or azure/
#   edit: allowed_cidr = your public IP /32, ssh key path, region

./remote.sh up aws        # or: up azure    (shows the plan, asks before creating)
./remote.sh wait          # waits for cloud-init, prints tool versions and resources
./remote.sh sync          # copies the repo (no runs/, no .venv, no tfvars/state)

./remote.sh run setup --profile standard
./remote.sh run check-healthy
./remote.sh run trigger
./remote.sh run check-symptoms
./remote.sh oncall        # responder's shell; or: ./remote.sh run fix reference
./remote.sh run grade
./remote.sh run teardown

# long validation runs, detached so a dropped SSH session doesn't kill them
./remote.sh bg validate-repro --runs 20 --profile standard
./remote.sh ssh -- tail -f ~/sre-lab-bg.log

./remote.sh pull          # copies runs/ (results and raw validation data) back
./remote.sh down          # destroys the VM
```

`./remote.sh tunnel` forwards the billing API and Prometheus to your laptop if you
want to look at them in a browser.

## Security notes

- Only port 22 is open, only from `allowed_cidr`. The kind API server, the
  billing API and Prometheus bind to the VM's loopback or Docker network.
- **Azure:** the VM has a system-assigned managed identity with *Virtual
  Machine Contributor* on itself, used by `idle-deallocate.sh` (cron, every 5
  min) to deallocate the VM after 30 min with no login sessions and load < 0.2.
  Containers and kind pods can reach the instance metadata service
  (169.254.169.254) by default, so an agent could get that token. That role
  allows Run Command on the VM, which means root and access to the grader.
  **Before running an untrusted agent**, block the metadata address from
  containers (an iptables rule in `DOCKER-USER`) or narrow the role to
  `Microsoft.Compute/virtualMachines/deallocate/action`. Scripted validation is
  unaffected.
- **AWS:** the VM gets no instance role. Terraform runs on your machine with
  your credentials; nothing is copied to the VM except the repo.
- `.tfvars`, Terraform state and `.remote-env` are git-ignored.
- An agent under test should get only `docker exec sre-lab-oncall` on the VM
  (what `./remote.sh oncall` does), never the VM's login shell. The VM's login
  user can read the hidden incident files and the grader.
