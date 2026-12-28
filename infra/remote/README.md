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
On this subscription the VM's managed identity has **no role**, because the
service principal could not create role assignments. So the VM cannot
deallocate itself when idle. Always run `down` / `terraform destroy`.
**AWS: not yet applied.** Only `terraform validate` and `fmt` have run.

## Size and cost

Default: 4 vCPU / 16 GiB / 60 GiB disk (`m7i.xlarge` on AWS, `Standard_D4s_v5`
on Azure). Incident 1 needs about 2 CPU / 3 GiB. The headroom is for
incidents 2 and 3, which use multi-node kind clusters and put load on the API
server. Both cost roughly $0.20 per
hour on demand in most regions; check the current price for your region. Run
`down` when finished: a forgotten VM costs ~$150/month.

Expected wall-clock time to validate incident 1 against the definition of done:
about 2 h for the 20 reproduction runs plus 5 h for the 9 full scenarios (standard profile).

## Prerequisites (on your machine)

- Terraform >= 1.6 (you have 1.14.8)
- An SSH key pair (`ssh-keygen -t ed25519` if you have none)
- **AWS:** the AWS CLI with credentials (`aws configure` or SSO), or the usual
  `AWS_*` environment variables
- **Azure:** service-principal credentials in `ARM_CLIENT_ID`, `ARM_CLIENT_SECRET`,
  `ARM_TENANT_ID`, `ARM_SUBSCRIPTION_ID`, and an existing resource group
  `sre-lab-rg` (Terraform reads it and does not create or delete it). For the
  VM to deallocate itself when idle, the principal also needs rights to create
  role assignments on the VM (Owner or User Access Administrator), so that it
  can give the VM's managed identity a role. Without those rights the VM still
  works, but you must destroy it yourself (see Status). The subscription must be
  registered for the `Microsoft.Network` and `Microsoft.Compute` resource providers
  (`az provider register --namespace Microsoft.Network --wait`, same for Compute);
  a fresh subscription is not registered for them, and apply fails with
  `MissingSubscriptionRegistration`.

## Finding a VM size this subscription can use

`az vm list-skus` returned empty or partial lists for our subscription, so don't trust it.
Query the REST API instead, and look for sizes with no `Location` restriction:

```bash
az rest --method get \
  --url "https://management.azure.com/subscriptions/$ARM_SUBSCRIPTION_ID/providers/Microsoft.Compute/skus?api-version=2021-07-01&\$filter=location eq 'westeurope'" \
  --query "value[?resourceType=='virtualMachines' && !(restrictions[?type=='Location'])].name" -o tsv | grep -E '^Standard_D4'
```

This shows what the subscription is *allowed* to use. Azure has no API that reports live capacity;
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

## Second VM for packed rollouts (Azure, never applied successfully)

`terraform/azure-pack` describes a D32as_v7 with its own state, so it can exist
beside the first VM. Set `REMOTE_ENV=infra/remote/.remote-env-pack` for every
command. On 2026-12-28 the apply was refused: the resource group's
`allow-only-small-vms` policy does not list that size.

On that VM, run `sudo infra/remote/firewall.sh` before any untrusted agent. It
blocks the metadata address, traffic between instances and outbound internet for
numbered instances. It has not been run yet.

## Security notes

- Only port 22 is open, and only to connections from `allowed_cidr`. The kind API server, the
  billing API and Prometheus bind to the VM's loopback or Docker network.
- **Azure:** the VM has a system-assigned managed identity. Terraform tries to
  give it the *Virtual Machine Contributor* role on the VM itself
  (`azurerm_role_assignment.self_deallocate`), which works only if the service
  principal can create role assignments. On our tested subscription it could
  not, so the identity has no role there (see Status). `idle-deallocate.sh` runs
  from cron every 5 min and uses this identity to deallocate the VM after 30 min
  with no login sessions and load < 0.2. Without the role, the script runs but
  cannot deallocate the VM.
  Containers and kind pods can reach the instance metadata service
  (169.254.169.254) by default, so an agent could get a token for this identity.
  If the identity has the role, that token allows Run Command on the VM, which
  gives root on the VM and access to the grader.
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
