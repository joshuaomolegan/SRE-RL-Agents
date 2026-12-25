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

**Not yet run against a real cloud account.** No AWS or Azure credentials were
available on the development machine. What has been checked:
`terraform validate` passes for both modules (providers aws 6.75.0, azurerm
5.16.0), `terraform fmt` is clean, `remote.sh` passes `bash -n`, and
`cloud-init.yaml` parses. The first real `up` + `wait` is the remaining test.
Report anything that fails and it will be fixed.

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
- **Azure:** the Azure CLI, logged in (`az login`), and your subscription id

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
- The VM gets no cloud credentials or instance role. Terraform runs on your
  machine with your credentials; nothing is copied to the VM except the repo.
- `.tfvars`, Terraform state and `.remote-env` are git-ignored.
- An agent under test should get only `docker exec sre-lab-oncall` on the VM
  (what `./remote.sh oncall` does), never the VM's login shell. The VM's login
  user can read the hidden incident files and the grader.
