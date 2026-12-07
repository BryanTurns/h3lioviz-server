"""Runs one benchmark job on the EC2 instance; started by run_ec2_bench.py through SSM.

Usage (as root, from the job directory the SSM command downloaded):

    python3 remote_runner.py job.json

job.json says which image to pull, which run to copy from S3, which harness
options to pass and where in S3 the job lives. Everything this prints also goes
to progress.log, which is uploaded every few seconds so the machine that
started the job can show it. The harness's results, its log and job-result.json
(image pull and run download times, exit code) are uploaded to <job>/output/.

Only the Python standard library, the AWS CLI and Docker are used: all three
are on Amazon Linux 2023 once the user data has installed Docker.
"""

import json
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

UPLOAD_EVERY_S = 10


class Progress:
    """A log file that is also printed and uploaded to S3 in the background."""

    def __init__(self, path, s3_url):
        self.path = path
        self.s3_url = s3_url
        self.file = open(path, "a", buffering=1)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._uploaded_size = -1
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def write(self, text):
        with self._lock:
            self.file.write(text)
        sys.stdout.write(text)
        sys.stdout.flush()

    def line(self, text):
        self.write(time.strftime("[%H:%M:%S] ") + text + "\n")

    def upload(self):
        with self._lock:
            self.file.flush()
            size = self.path.stat().st_size
        if size == self._uploaded_size:
            return
        result = subprocess.run(
            ["aws", "s3", "cp", str(self.path), self.s3_url, "--only-show-errors"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            self._uploaded_size = size

    def _loop(self):
        while not self._stop.wait(UPLOAD_EVERY_S):
            self.upload()

    def close(self):
        self._stop.set()
        self._thread.join()
        self.upload()


def run(progress, cmd, **kwargs):
    """Run a command, sending its output to the progress log; returns its exit code."""
    progress.line("$ " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, **kwargs)
    for line in proc.stdout:
        progress.write(line)
    return proc.wait()


def checked(progress, cmd, what):
    code = run(progress, cmd)
    if code != 0:
        raise RuntimeError(f"{what} failed with exit code {code}")


def main():
    job_path = Path(sys.argv[1]).resolve()
    job = json.loads(job_path.read_text())
    work = job_path.parent
    out = work / "output"
    out.mkdir(exist_ok=True)
    s3_job = f"s3://{job['bucket']}/{job['prefix']}"
    progress = Progress(work / "progress.log", f"{s3_job}/progress.log")
    result = {"job": job["id"], "steps": {}}
    code = 1
    try:
        start = time.time()
        # The user data installs and starts Docker; wait for it to finish
        run(progress, ["cloud-init", "status", "--wait"])
        checked(progress, ["systemctl", "is-active", "--quiet", "docker"], "Docker")
        result["steps"]["wait_for_instance_s"] = time.time() - start

        bench = work / "bench-code"
        with tarfile.open(work / "bench.tar.gz") as tar:
            tar.extractall(bench)
        server_code = None
        if (work / "server-code.tar.gz").exists():
            server_code = work / "server-code"
            with tarfile.open(work / "server-code.tar.gz") as tar:
                tar.extractall(server_code)

        start = time.time()
        checked(progress, ["docker", "pull", "--quiet", job["image"]], "docker pull")
        result["steps"]["image_pull_s"] = time.time() - start
        digest = subprocess.run(
            ["docker", "image", "inspect", job["image"], "--format", "{{json .RepoDigests}}"],
            capture_output=True,
            text=True,
        )
        result["image_digests"] = json.loads(digest.stdout) if digest.returncode == 0 else None

        # The run's first copy to this disk, as the server does on first access
        run_dir = Path("/data") / job["run_name"]
        run_dir.mkdir(parents=True, exist_ok=True)
        start = time.time()
        checked(
            progress,
            ["aws", "s3", "cp", "--recursive", "--only-show-errors", job["run_s3"].rstrip("/") + "/", str(run_dir)],
            "run download",
        )
        result["steps"]["run_download_s"] = time.time() - start
        result["run_bytes"] = sum(p.stat().st_size for p in run_dir.iterdir() if p.is_file())
        progress.line(
            f"downloaded {result['run_bytes'] / 1024**3:.2f} GiB in {result['steps']['run_download_s']:.1f} s"
        )

        cmd = [
            "python3",
            str(bench / "bench" / "run_server_bench.py"),
            "--run", str(run_dir),
            "--image", job["image"],
            "--label", job["label"],
            "--out", str(out / "result.json"),
        ]
        if server_code is not None:
            cmd += ["--server-code", str(server_code)]
        cmd += job["harness_args"]
        start = time.time()
        code = run(progress, cmd)
        result["steps"]["harness_s"] = time.time() - start
        result["harness_exit_code"] = code
    except Exception as exc:  # report it in the job result, then fail
        progress.line(f"ERROR: {exc!r}")
        result["error"] = repr(exc)
    finally:
        (out / "job-result.json").write_text(json.dumps(result, indent=1))
        subprocess.run(
            ["aws", "s3", "cp", "--recursive", "--only-show-errors", str(out), f"{s3_job}/output/"],
        )
        progress.line(f"finished with exit code {code}")
        progress.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
