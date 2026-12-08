#!/usr/bin/env python3
"""Run the server pipeline benchmark on a fresh EC2 instance.

    run_ec2_bench.py run     --profile P --run-s3 s3://B/data/h3lioviz/pv-ready-data-58463 [-- harness options]
    run_ec2_bench.py cleanup --profile P [--yes]

"run" first creates what it needs if it is missing (a private results bucket,
and an instance role that can use SSM, read runs from the run's bucket and
write the results bucket), then launches one instance, runs bench/run_server_bench.py on it through SSM
Run Command, shows its progress, downloads the results to
bench/results/ec2/<job>/ and terminates the instance. The instance also shuts
itself down (and so terminates) after --max-hours, in case this script cannot.

Needs Python 3.8+ and the AWS CLI v2, signed in to the profile (aws sso login).
See README.md beside this file.
"""

import argparse
import datetime
import json
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path

EC2_DIR = Path(__file__).resolve().parent
BENCH_DIR = EC2_DIR.parent

ROLE_NAME = "H3liovizBenchInstance"
POLICY_NAME = "H3liovizBenchJobs"
SSM_POLICY_ARN = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
TAG_KEY = "h3lioviz-bench"
# Amazon Linux 2023 has the SSM agent, the AWS CLI and Python 3 already
AMI_PARAMETER = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
DEFAULT_IMAGE = "public.ecr.aws/swx-trec/pvw-h3lioviz-osmesa:dev"
# What the production servers run on
DEFAULT_INSTANCE_TYPE = "c8a.8xlarge"
RESULTS_EXPIRE_DAYS = 90
TERMINAL_STATUSES = {"Success", "Failed", "TimedOut", "Cancelled", "Cancelling"}
# SSM Run Command's longest executionTimeout
MAX_HOURS = 48
# The root volume also holds the OS, Docker and the server image
VOLUME_OVERHEAD_GIB = 15


class AwsError(RuntimeError):
    pass


class Aws:
    def __init__(self, profile, region):
        self.profile = profile
        self.region = region

    def __call__(self, *args, json_out=True, check=True, region=None):
        cmd = ["aws", *args, "--profile", self.profile]
        if region or self.region:
            cmd += ["--region", region or self.region]
        if json_out:
            cmd += ["--output", "json"]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            if check:
                raise AwsError(f"aws {' '.join(args[:2])}: {result.stderr.strip()}")
            return None
        if not json_out:
            return result.stdout
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def account(self):
        try:
            return self("sts", "get-caller-identity")["Account"]
        except AwsError as exc:
            sys.exit(f"{exc}\nSign in first: aws sso login --profile {self.profile}")

    def resolved_region(self):
        if self.region:
            return self.region
        out = subprocess.run(
            ["aws", "configure", "get", "region", "--profile", self.profile], capture_output=True, text=True
        ).stdout.strip()
        if not out:
            sys.exit(f"Profile {self.profile} has no region; pass --region")
        self.region = out
        return out


def results_bucket_name(account, region):
    return f"h3lioviz-bench-{account}-{region}"


# ---------------------------------------------------------------- cost


def on_demand_price(aws, instance_type, region):
    """USD per hour for a Linux on-demand instance of this type in this region, or None if the
    Pricing API can't say (it needs the pricing:GetProducts permission)."""
    try:
        location = aws("ssm", "get-parameter", "--name",
                       f"/aws/service/global-infrastructure/regions/{region}/longName")["Parameter"]["Value"]
        fields = [("instanceType", instance_type), ("location", location), ("operatingSystem", "Linux"),
                  ("tenancy", "Shared"), ("preInstalledSw", "NA"), ("capacitystatus", "Used")]
        found = aws(
            "pricing", "get-products", "--service-code", "AmazonEC2",
            "--filters", *[f"Type=TERM_MATCH,Field={name},Value={value}" for name, value in fields],
            region="us-east-1",  # the Pricing API is only served from a few regions
        )
        for item in found.get("PriceList", []):
            for term in json.loads(item)["terms"]["OnDemand"].values():
                for dimension in term["priceDimensions"].values():
                    price = float(dimension["pricePerUnit"]["USD"])
                    if dimension["unit"] == "Hrs" and price > 0:
                        return price
    except (AwsError, KeyError, ValueError):
        pass
    return None


def format_duration(seconds):
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min {secs} s"


def job_cost(instance_type, price, launched_at, online_at, ended_at):
    """What the job's instance cost: Linux on-demand instances are billed per second, 60 s at
    least. The EBS volume, S3 and data transfer add a few cents and are not included."""
    cost = {
        "instance_type": instance_type,
        "usd_per_hour": price,
        "joined_ssm_s": round(online_at - launched_at, 1)
        if launched_at is not None and online_at is not None else None,
        "billed_seconds": None,
        "estimated_usd": None,
        "includes": "EC2 instance time only",
    }
    if launched_at is not None and ended_at is not None:
        billed = max(60.0, ended_at - launched_at)
        cost["billed_seconds"] = round(billed, 1)
        if price is not None:
            cost["estimated_usd"] = round(price * billed / 3600, 4)
    return cost


def cost_line(cost):
    if cost["estimated_usd"] is not None:
        return (f"Estimated cost: ${cost['estimated_usd']:.2f} "
                f"({format_duration(cost['billed_seconds'])} of {cost['instance_type']} "
                f"at ${cost['usd_per_hour']:.3f}/h; instance time only)")
    if cost["billed_seconds"] is not None:
        return (f"The instance ran {format_duration(cost['billed_seconds'])}; "
                "its price could not be looked up, so there is no cost estimate")
    if cost["usd_per_hour"] is not None:
        return f"The instance is still running, at ${cost['usd_per_hour']:.3f} an hour"
    return "The instance is still running, and its price could not be looked up"


# ---------------------------------------------------------------- resources


def instance_policy(data_buckets, results_bucket):
    policy = json.loads((EC2_DIR / "iam" / "bench-instance.policy.json").read_text())
    for statement in policy["Statement"]:
        if statement["Sid"] == "ListRuns":
            statement["Resource"] = [f"arn:aws:s3:::{b}" for b in data_buckets]
        elif statement["Sid"] == "ReadRuns":
            statement["Resource"] = [f"arn:aws:s3:::{b}/data/h3lioviz/*" for b in data_buckets]
        else:
            statement["Resource"] = statement["Resource"].replace("${RESULTS_BUCKET}", results_bucket)
    return policy


def allowed_data_buckets(aws):
    """Buckets the role can already read runs from (from its current policy)."""
    current = aws("iam", "get-role-policy", "--role-name", ROLE_NAME, "--policy-name", POLICY_NAME, check=False)
    if not current:
        return set()
    for statement in current["PolicyDocument"]["Statement"]:
        if statement.get("Sid") == "ListRuns":
            resources = statement["Resource"]
            resources = [resources] if isinstance(resources, str) else resources
            return {r.rsplit(":", 1)[-1] for r in resources}
    return set()


def check_run(aws, run_s3, volume_gib):
    """Stop before launching anything if the run can't be read, or won't fit on the instance's disk.

    Uses your own credentials, not the instance role's, so it can't prove the role can read the
    run (the role's policy is set by ensure_resources); it does catch a missing bucket or run.
    """
    bucket, _, prefix = run_s3[len("s3://"):].partition("/")
    prefix = prefix.rstrip("/") + "/"
    try:
        listing = aws("s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix)
    except AwsError as exc:
        hint = ""
        if "NoSuchBucket" in str(exc):
            hint = "\nThe bucket does not exist; this script does not create the bucket that holds runs."
        elif "AccessDenied" in str(exc):
            hint = (
                "\nThis profile cannot read it. If the bucket is in another account, its bucket policy "
                f"must also allow the instance role {ROLE_NAME} of the account that runs the benchmark."
            )
        sys.exit(f"Cannot read {run_s3}: {exc}{hint}")
    files = [o for o in listing.get("Contents", []) if not o["Key"].endswith("/")]
    if not files:
        sys.exit(f"No files under {run_s3}/ (is the run's folder name right? it is pv-ready-data-<id>)")
    size = sum(o["Size"] for o in files)
    print(f"Run: {len(files)} files, {size / 1024**3:.2f} GiB")
    if not any(o["Key"].endswith("metadata.json") for o in files):
        print("Warning: no metadata.json in the run; the benchmark will not know its CME times", file=sys.stderr)
    room = volume_gib - VOLUME_OVERHEAD_GIB
    if size / 1024**3 > room:
        sys.exit(f"The run ({size / 1024**3:.1f} GiB) will not fit on a {volume_gib} GiB volume; raise --volume-gib")


def ensure_resources(aws, results_bucket, data_bucket):
    """Create the results bucket, role and instance profile if missing, and let
    the role read runs from data_bucket. Safe to repeat; returns True if the
    instance profile was just created (EC2 takes a few seconds to accept it)."""
    region = aws.resolved_region()

    if aws("s3api", "head-bucket", "--bucket", results_bucket, check=False) is None:
        create = ["s3api", "create-bucket", "--bucket", results_bucket]
        if region != "us-east-1":
            create += ["--create-bucket-configuration", f"LocationConstraint={region}"]
        aws(*create)
        aws(
            "s3api", "put-public-access-block", "--bucket", results_bucket,
            "--public-access-block-configuration",
            "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true",
            json_out=False,
        )
        lifecycle = {"Rules": [{
            "ID": "expire-bench-jobs", "Status": "Enabled", "Filter": {"Prefix": "runs/"},
            "Expiration": {"Days": RESULTS_EXPIRE_DAYS},
        }]}
        aws(
            "s3api", "put-bucket-lifecycle-configuration", "--bucket", results_bucket,
            "--lifecycle-configuration", json.dumps(lifecycle), json_out=False,
        )
        print(f"Created results bucket {results_bucket} (private; jobs expire after {RESULTS_EXPIRE_DAYS} days)")

    if aws("iam", "get-role", "--role-name", ROLE_NAME, check=False) is None:
        aws(
            "iam", "create-role", "--role-name", ROLE_NAME,
            "--assume-role-policy-document", (EC2_DIR / "iam" / "bench-instance.trust.json").read_text(),
            "--description", "EC2 instances that run the h3lioviz server benchmark",
        )
        aws("iam", "attach-role-policy", "--role-name", ROLE_NAME, "--policy-arn", SSM_POLICY_ARN, json_out=False)
        print(f"Created role {ROLE_NAME}")
    buckets = allowed_data_buckets(aws)
    if data_bucket not in buckets:
        buckets.add(data_bucket)
        aws(
            "iam", "put-role-policy", "--role-name", ROLE_NAME, "--policy-name", POLICY_NAME,
            "--policy-document", json.dumps(instance_policy(sorted(buckets), results_bucket)), json_out=False,
        )
        print(f"Role {ROLE_NAME} can now read runs from s3://{data_bucket}/data/h3lioviz/")

    created = False
    profile = aws("iam", "get-instance-profile", "--instance-profile-name", ROLE_NAME, check=False)
    if profile is None:
        aws("iam", "create-instance-profile", "--instance-profile-name", ROLE_NAME)
        profile = aws("iam", "get-instance-profile", "--instance-profile-name", ROLE_NAME)
        created = True
        print(f"Created instance profile {ROLE_NAME}")
    if not any(r["RoleName"] == ROLE_NAME for r in profile["InstanceProfile"]["Roles"]):
        aws(
            "iam", "add-role-to-instance-profile", "--instance-profile-name", ROLE_NAME,
            "--role-name", ROLE_NAME, json_out=False,
        )
        created = True
    return created


# ---------------------------------------------------------------- run


def tar_directory(path, out, arcname, exclude=()):
    def keep(info):
        parts = Path(info.name).parts
        if "__pycache__" in parts or any(
            info.name == f"{arcname}/{e}" or info.name.startswith(f"{arcname}/{e}/") for e in exclude
        ):
            return None
        return info

    with tarfile.open(out, "w:gz") as tar:
        tar.add(path, arcname=arcname, filter=keep)


def require_default_vpc(aws):
    """Without --subnet-id, EC2 picks a subnet of the default VPC, if there is one."""
    vpcs = aws("ec2", "describe-vpcs", "--filters", "Name=isDefault,Values=true")["Vpcs"]
    if not vpcs:
        sys.exit("This region has no default VPC; pass --subnet-id (a subnet with a public IP or a NAT)")


def user_data(max_minutes):
    return f"""#!/bin/bash
# Stop (and so terminate) even if nothing else does
shutdown -h +{max_minutes}
dnf install -y docker
systemctl enable --now docker
"""


def wait_for_ssm(aws, instance_id, timeout_s=900):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        info = aws(
            "ssm", "describe-instance-information", "--filters", f"Key=InstanceIds,Values={instance_id}"
        )["InstanceInformationList"]
        if info and info[0].get("PingStatus") == "Online":
            return
        state = aws("ec2", "describe-instances", "--instance-ids", instance_id)["Reservations"][0]["Instances"][0][
            "State"
        ]["Name"]
        if state in ("shutting-down", "terminated", "stopped"):
            raise RuntimeError(f"instance {instance_id} is {state} before it joined SSM")
        time.sleep(10)
    raise RuntimeError(f"instance {instance_id} did not join SSM in {timeout_s} s (does its subnet reach the internet?)")


def print_new_progress(aws, url, printed):
    text = aws("s3", "cp", url, "-", json_out=False, check=False)
    if not text:
        return printed
    lines = text.splitlines()
    for line in lines[printed:]:
        print("  | " + line)
    return len(lines)


def run(args):
    if not args.run_s3.startswith("s3://"):
        sys.exit("--run-s3 must be an s3:// URL")
    run_name = args.run_s3.rstrip("/").rsplit("/", 1)[-1]
    if not run_name.startswith("pv-ready-data-"):
        sys.exit("--run-s3 must end with the run's pv-ready-data-<id> folder")
    harness_args = args.harness_args
    if harness_args and harness_args[0] == "--":
        harness_args = harness_args[1:]
    for reserved in ("--run", "--image", "--out", "--label", "--server-code"):
        if any(a == reserved or a.startswith(reserved + "=") for a in harness_args):
            sys.exit(f"{reserved} is set by this script; pass it to run_ec2_bench.py instead")

    aws = Aws(args.profile, args.region)
    account = aws.account()
    region = aws.resolved_region()
    bucket = args.results_bucket or results_bucket_name(account, region)
    data_bucket = args.run_s3[len("s3://"):].split("/", 1)[0]
    check_run(aws, args.run_s3, args.volume_gib)
    ensure_resources(aws, bucket, data_bucket)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    job_id = f"{args.label}-{stamp}-{uuid.uuid4().hex[:4]}"
    prefix = f"runs/{job_id}"
    s3_job = f"s3://{bucket}/{prefix}"
    local_out = args.out_dir or BENCH_DIR / "results" / "ec2" / job_id
    print(f"Job {job_id}: {args.instance_type}, image {args.image}, run {args.run_s3}")

    # Job inputs
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        tar_directory(BENCH_DIR, tmp / "bench.tar.gz", "bench", exclude=("results",))
        if args.server_code:
            tar_directory(args.server_code, tmp / "server-code.tar.gz", ".")
        job = {
            "id": job_id,
            "bucket": bucket,
            "prefix": prefix,
            "image": args.image,
            "run_s3": args.run_s3,
            "run_name": run_name,
            "label": args.label,
            "harness_args": harness_args,
        }
        (tmp / "job.json").write_text(json.dumps(job, indent=1))
        (tmp / "remote_runner.py").write_text((EC2_DIR / "remote_runner.py").read_text())
        aws("s3", "cp", "--recursive", "--only-show-errors", str(tmp), f"{s3_job}/input/", json_out=False)

    price = on_demand_price(aws, args.instance_type, region)
    if price is not None:
        print(f"{args.instance_type}: ${price:.3f} an hour on demand")
    else:
        print(f"Could not look up the price of {args.instance_type} (needs pricing:GetProducts); no cost estimate")

    ami = aws("ssm", "get-parameter", "--name", AMI_PARAMETER)["Parameter"]["Value"]
    launch = [
        "ec2", "run-instances",
        "--image-id", ami,
        "--instance-type", args.instance_type,
        "--count", "1",
        "--iam-instance-profile", f"Name={ROLE_NAME}",
        "--instance-initiated-shutdown-behavior", "terminate",
        "--user-data", user_data(int(args.max_hours * 60)),
        "--metadata-options", "HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=2",
        "--block-device-mappings", json.dumps([{
            "DeviceName": "/dev/xvda",
            "Ebs": {"VolumeSize": args.volume_gib, "VolumeType": "gp3", "Iops": 3000,
                    "Throughput": 125, "DeleteOnTermination": True},
        }]),
        "--tag-specifications", json.dumps([
            {"ResourceType": "instance",
             "Tags": [{"Key": TAG_KEY, "Value": job_id}, {"Key": "Name", "Value": f"h3lioviz-bench {job_id}"}]},
            {"ResourceType": "volume", "Tags": [{"Key": TAG_KEY, "Value": job_id}]},
        ]),
    ]
    if args.subnet_id:
        launch += ["--subnet-id", args.subnet_id]
    else:
        require_default_vpc(aws)

    instance_id = None
    status = None
    terminate_failed = False
    launched_at = online_at = ended_at = None
    try:
        for attempt in range(6):
            try:
                instance_id = aws(*launch)["Instances"][0]["InstanceId"]
                launched_at = time.time()
                break
            except AwsError as exc:
                # A just-created instance profile is not usable for a few seconds
                if "iamInstanceProfile" in str(exc) and attempt < 5:
                    time.sleep(10)
                    continue
                raise
        print(f"Launched {instance_id} ({ami}); waiting for it to join SSM")
        wait_for_ssm(aws, instance_id)
        online_at = time.time()

        commands = [
            "set -euo pipefail",
            "mkdir -p /opt/bench-job && cd /opt/bench-job",
            f"aws s3 cp --recursive --only-show-errors {s3_job}/input/ .",
            "python3 remote_runner.py job.json",
        ]
        params = {"commands": commands, "executionTimeout": [str(int(args.max_hours * 3600))]}
        command_id = aws(
            "ssm", "send-command",
            "--instance-ids", instance_id,
            "--document-name", "AWS-RunShellScript",
            "--comment", f"h3lioviz bench {job_id}"[:100],
            "--parameters", json.dumps(params),
            "--output-s3-bucket-name", bucket,
            "--output-s3-key-prefix", f"{prefix}/ssm",
        )["Command"]["CommandId"]
        print(f"Running (SSM command {command_id}); progress:")

        printed = 0
        while True:
            time.sleep(15)
            printed = print_new_progress(aws, f"{s3_job}/progress.log", printed)
            invocation = aws(
                "ssm", "get-command-invocation", "--command-id", command_id, "--instance-id", instance_id,
                check=False,
            )
            if invocation and invocation["Status"] in TERMINAL_STATUSES:
                status = invocation["Status"]
                printed = print_new_progress(aws, f"{s3_job}/progress.log", printed)
                if status != "Success":
                    print(invocation.get("StandardErrorContent", "")[-2000:], file=sys.stderr)
                break
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        status = "Interrupted"
    except (AwsError, RuntimeError) as exc:
        # For example the instance never joined SSM, or an AWS call failed
        print(f"\nError: {exc}", file=sys.stderr)
        status = "Error"
    finally:
        # Ctrl+C here (a second one, if the run was interrupted) skips the rest of the
        # download, but never the terminate call below, which ignores it
        try:
            local_out.mkdir(parents=True, exist_ok=True)
            aws("s3", "cp", "--recursive", "--only-show-errors", f"{s3_job}/output/", str(local_out),
                json_out=False, check=False)
            aws("s3", "cp", "--only-show-errors", f"{s3_job}/progress.log", str(local_out / "progress.log"),
                json_out=False, check=False)
        except KeyboardInterrupt:
            print("\nInterrupted again: skipping the rest of the download", file=sys.stderr)
        previous_handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            if instance_id:
                if args.keep:
                    print(f"Kept {instance_id}; it stops itself {args.max_hours} h after launch. "
                          f"Connect: aws ssm start-session --profile {args.profile} --target {instance_id}")
                else:
                    print(f"Terminating {instance_id} (Ctrl+C is ignored until this is done)")
                    try:
                        aws("ec2", "terminate-instances", "--instance-ids", instance_id)
                        ended_at = time.time()
                        print(f"Terminated {instance_id}")
                    except AwsError as exc:
                        # Most likely the credentials expired during the run. Don't lose the
                        # results message over it, and say how to finish the job.
                        terminate_failed = True
                        where = f"--profile {args.profile} --region {aws.region}"
                        print(
                            f"\nCould not terminate {instance_id}: {exc}\n"
                            f"It is still running, and stops itself {args.max_hours} h after launch.\n"
                            f"To terminate it now, sign in again and run:\n"
                            f"  {sys.argv[0]} cleanup {where} --yes\n"
                            f"or, for only this instance:\n"
                            f"  aws ec2 terminate-instances {where} --instance-ids {instance_id}",
                            file=sys.stderr,
                        )
        finally:
            signal.signal(signal.SIGINT, previous_handler)

    print(f"\nStatus: {status}\nResults: {local_out}\nIn S3: {s3_job}/")
    if instance_id:
        cost = job_cost(args.instance_type, price, launched_at, online_at, ended_at)
        local_out.mkdir(parents=True, exist_ok=True)
        (local_out / "cost.json").write_text(json.dumps(cost, indent=1))
        print(cost_line(cost))
    if status != "Success" or terminate_failed:
        sys.exit(1)


# ---------------------------------------------------------------- cleanup


def cleanup(args):
    aws = Aws(args.profile, args.region)
    aws.account()
    found = aws(
        "ec2", "describe-instances",
        "--filters", f"Name=tag-key,Values={TAG_KEY}",
        "Name=instance-state-name,Values=pending,running,stopping,stopped",
    )
    instances = [i for r in found["Reservations"] for i in r["Instances"]]
    if not instances:
        print("No benchmark instances")
        return
    for i in instances:
        job = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == TAG_KEY), "?")
        print(f"{i['InstanceId']}  {i['State']['Name']:8}  {i['InstanceType']:12}  {i['LaunchTime']}  {job}")
    if not args.yes:
        print("Pass --yes to terminate them")
        return
    aws("ec2", "terminate-instances", "--instance-ids", *[i["InstanceId"] for i in instances])
    print(f"Terminated {len(instances)}")


# ---------------------------------------------------------------- main


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--profile", required=True, help="AWS CLI profile")
        p.add_argument("--region", help="AWS region; default: the profile's")

    p = sub.add_parser("run", help="benchmark on a new instance",
                       description="Options after -- go to bench/run_server_bench.py, e.g. -- --quick")
    common(p)
    p.add_argument("--run-s3", required=True, help="s3://<bucket>/data/h3lioviz/pv-ready-data-<id>")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="server image; default: %(default)s")
    p.add_argument("--server-code", type=Path,
                   help="a local pvw/server directory to mount over the image's, to test unpublished code")
    p.add_argument("--instance-type", default=DEFAULT_INSTANCE_TYPE, help="default: %(default)s")
    p.add_argument("--volume-gib", type=int, default=60, help="root gp3 volume size; default: %(default)s")
    p.add_argument("--subnet-id", help="default: a default subnet of the default VPC")
    p.add_argument("--label", default="ec2", help="name for the job and its results; default: %(default)s")
    p.add_argument("--max-hours", type=float, default=3,
                   help="the instance shuts itself down after this; default: %(default)s")
    p.add_argument("--keep", action="store_true", help="leave the instance running afterwards, to inspect it")
    p.add_argument("--results-bucket", help="default: h3lioviz-bench-<account>-<region>")
    p.add_argument("--out-dir", type=Path, help="default: bench/results/ec2/<job>/")
    p.add_argument("harness_args", nargs=argparse.REMAINDER, help="-- then options for run_server_bench.py")
    p.set_defaults(func=run)

    p = sub.add_parser("cleanup", help="list, and with --yes terminate, leftover benchmark instances")
    common(p)
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cleanup)

    args = parser.parse_args()
    if getattr(args, "max_hours", None) is not None and not 0 < args.max_hours <= MAX_HOURS:
        parser.error(f"--max-hours must be above 0 and at most {MAX_HOURS} (SSM's limit for one command)")
    if getattr(args, "volume_gib", None) is not None and args.volume_gib < VOLUME_OVERHEAD_GIB + 5:
        parser.error(f"--volume-gib must be at least {VOLUME_OVERHEAD_GIB + 5}: the OS, Docker and the image "
                     f"take about {VOLUME_OVERHEAD_GIB}")
    if getattr(args, "server_code", None):
        args.server_code = args.server_code.expanduser().resolve()
        if not (args.server_code / "app.py").is_file():
            parser.error(f"--server-code has no app.py: {args.server_code}")
    try:
        args.func(args)
    except AwsError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
