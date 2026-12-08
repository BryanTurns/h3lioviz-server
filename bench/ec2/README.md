# Running the benchmark on EC2

`run_ec2_bench.py` runs [the server pipeline benchmark](../README.md) on a new EC2 instance,
so every result comes from the same kind of machine with nothing else running on it. It
launches the instance, runs the benchmark through SSM Run Command, shows its progress,
downloads the results and terminates the instance.

The script looks up the instance type's on-demand price before it launches (this needs the
`pricing:GetProducts` permission) and prints the estimated cost when the job ends. The default
type, `c8a.8xlarge`, is $1.724 an hour in us-east-1, and the `--max-hours` limit (3 by default)
caps a forgotten instance at about $5.

It needs Python 3.8+ and the AWS CLI v2, signed in to the profile you pass
(`aws sso login --profile <profile>`). Nothing is installed on your machine, and no SSH key or
open port is needed.

## AWS resources

The first run in an account creates what it needs, and later runs reuse it:

| What | Name | For |
| --- | --- | --- |
| S3 bucket | `h3lioviz-bench-<account>-<region>` | job inputs, progress and results under `runs/`, which expire after 90 days; public access is blocked |
| IAM role and instance profile | `H3liovizBenchInstance` | the instance: SSM (`AmazonSSMManagedInstanceCore`), reading runs from `s3://<runs bucket>/data/h3lioviz/`, and reading and writing the results bucket's `runs/` |

The bucket that holds the runs is not created: it must already exist and contain the run's
`pv-ready-data-<id>` folder. Before it creates or launches anything, `run` lists that folder
with your own credentials and stops if the bucket or run is missing or unreadable, or if the
run won't fit on the instance's volume (it needs about 15 GiB of the volume for the OS, Docker
and the image). It then adds the bucket to the role's read permissions if it isn't there yet.
The role's policies are in [`iam/`](iam/); `run_ec2_bench.py` fills in their `${...}` resources.

If the runs bucket is in a different account from the one that runs the benchmark, the role's
policy is not enough: the bucket's own policy must also allow the `H3liovizBenchInstance` role
of the benchmark's account to read `data/h3lioviz/*`. Your own read access, which the check
uses, doesn't prove the role can read it, so a first run against a bucket in another account
can still fail at the download step; its error is in `progress.log`.

The instance uses the region's default VPC and its default security group (which allows
outbound traffic), and needs a public IP to reach SSM, S3 and the public image registry. In a
region without a default VPC, pass `--subnet-id` with a subnet that can reach the internet.

## Running a benchmark

```sh
bench/ec2/run_ec2_bench.py run --profile NAFN-Development \
  --run-s3 s3://<runs bucket>/data/h3lioviz/pv-ready-data-58463 \
  --label main -- --cold-reps 5
```

Everything after `--` goes to `run_server_bench.py` (for example `--quick`, `--cold-reps`,
`--setups`). The script sets `--run`, `--image`, `--label`, `--out` and `--server-code` itself.

| Option | Default | Description |
| --- | --- | --- |
| `--run-s3` | required | the run's folder in S3 |
| `--image` | `public.ecr.aws/swx-trec/pvw-h3lioviz-osmesa:dev` | server image; any image the instance can pull, e.g. a `sha-*` tag |
| `--server-code DIR` | none | upload a local `pvw/server` and mount it over the image's, to test code that has no published image |
| `--instance-type` | `c8a.8xlarge` | the production servers' type: 32 vCPU, 64 GiB, about $1.72 an hour on demand in us-east-1 |
| `--volume-gib` | 60 | root volume (gp3, 3000 IOPS, 125 MB/s, set explicitly so results don't depend on defaults); at least 20, since the OS, Docker and the image take about 15 |
| `--max-hours` | 3 | the instance shuts itself down, and so terminates, after this; at most 48, SSM's limit for one command |
| `--keep` | off | leave the instance running to inspect it with `aws ssm start-session` |
| `--label` | `ec2` | name for the job |

### What happens

1. `bench/` (without `results/`), the job settings and, with `--server-code`, the server code
   are uploaded to `s3://<results bucket>/runs/<job>/input/`.
2. An instance starts from the latest Amazon Linux 2023 AMI, which already has the SSM agent,
   the AWS CLI and Python. Its user data schedules a shutdown after `--max-hours` and installs
   Docker. It is tagged `h3lioviz-bench=<job>`, and shutting down terminates it.
3. Once it joins SSM, `remote_runner.py` runs on it as root. It pulls the image, copies the run
   from S3 to `/data/` (recording how long that took, as for a server's first access to a run),
   then runs `run_server_bench.py`. Its output is uploaded to `runs/<job>/progress.log` every
   10 seconds, and this script prints it.
4. The results are uploaded to `runs/<job>/output/`, downloaded to
   `bench/results/ec2/<job>/`, and the instance is terminated, including after an error or
   Ctrl-C. A second Ctrl+C during the download skips the rest of it, but never the termination,
   which ignores Ctrl+C.

The job's folder holds:
- `result.json` and `result.log`: the benchmark's results and ParaView's output.
- `job-result.json`: the image digest, image pull time, run download time and size, and the
  benchmark's exit code.
- `progress.log`: everything printed on the instance.

`cost.json` is written beside them by this script, on your machine:
- `usd_per_hour` is the on-demand price at the time of the job.
- `billed_seconds` is the time from launch to the termination call, at least 60 s. Linux
  on-demand instances are billed per second, with a 60 s minimum.
- `estimated_usd` is the price times the billed time. It covers the instance only: the EBS
  volume, S3 and data transfer add a few cents. It is empty if the price could not be looked up,
  or if the instance was kept or could not be terminated, because then the billed time isn't
  known. In those cases the script prints the hourly price instead.
- `joined_ssm_s` is how long the instance took to become reachable.

The benchmark records the instance type, AMI and availability zone in `result.json` itself.

## Leftover instances

If this script can't terminate the instance, the instance still stops itself after
`--max-hours`. That happens when the script is killed, or when your credentials expire during a
long run. In the second case the script still downloads the results, then prints the instance ID
and the commands to terminate it, and exits with an error. To find and terminate any benchmark
instances sooner:

```sh
bench/ec2/run_ec2_bench.py cleanup --profile NAFN-Development          # list
bench/ec2/run_ec2_bench.py cleanup --profile NAFN-Development --yes    # terminate
```
