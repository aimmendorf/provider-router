"""One bounded text-only trial via local llama-server or a short-lived SSH forward."""

import argparse, json, os, pathlib, re, secrets, shutil, subprocess as sp, time, urllib.request as http
from threading import Event, Thread


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument("prompt", type=pathlib.Path)
    parser.add_argument("--host")
    parser.add_argument("--port", type=int, default=18184)
    parser.add_argument(
        "--remote-server",
        help="Remote executable; defaults to llama-server.exe beside the model",
    )
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("port must be in 1024..65535")
    if not re.fullmatch(r"[A-Za-z]:/[\w./-]+\.gguf", args.model):
        parser.error("expected absolute Windows model path with / separators")
    if args.host is not None and not re.fullmatch(r"[A-Za-z0-9][\w.-]*", args.host):
        parser.error("bad host alias")
    if args.remote_server is None:
        args.remote_server = args.model.rsplit("/", 1)[0] + "/llama-server.exe"
    elif not re.fullmatch(r"[A-Za-z]:/[\w./-]+\.exe", args.remote_server):
        parser.error("expected absolute Windows executable path with / separators")
    return args


def main():
    a = parse_args()
    port = a.port
    flags = f"--host 127.0.0.1 --port {port} --no-webui -m {a.model} -c 2048 -b 128 -ub 128 -np 1 -t 3 --threads-batch 3 --alias worker"
    client = http.build_opener(http.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    stop = Event()
    start = time.monotonic()
    body = json.dumps(
        dict(
            model="worker",
            messages=[dict(role="user", content=a.prompt.read_text(encoding="utf8"))],
            max_tokens=256,
            temperature=0,
            stream=False,
            chat_template_kwargs={"enable_thinking": False},
        )
    ).encode()
    if a.host:
        server = a.remote_server
        cmd = f"$env:LLAMA_API_KEY=[guid]::NewGuid().ToString('N');$p=Start-Process '{server}' -ArgumentList '{flags} --fit-target 1600' -NoNewWindow -PassThru -RedirectStandardOutput NUL;try{{[Console]::WriteLine($env:LLAMA_API_KEY);Start-Sleep -Seconds 55}}finally{{if(!$p.HasExited){{$p.Kill();$p.WaitForExit()}}}}"
        proc = sp.Popen(
            [
                r"C:\Windows\System32\OpenSSH\ssh.exe",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=6",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{port}:127.0.0.1:{port}",
                a.host,
                cmd,
            ],
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.DEVNULL,
            text=True,
        )
        assert proc.stdout is not None  # stdout=PIPE above
        key = proc.stdout.readline().strip()
    else:
        exe = shutil.which("llama-server")
        if not exe:
            raise SystemExit("llama-server not found on PATH")
        key = secrets.token_hex(24)

        def free():
            text = sp.check_output(
                [exe, "--list-devices"], stderr=sp.STDOUT, text=True, timeout=5
            )
            match = re.search(r"(\d+) MiB free", text)
            if not match:
                raise RuntimeError("Cannot verify free VRAM")
            return int(match[1])

        if free() < 13500 or os.stat(a.model).st_size > 8500000000:
            raise SystemExit("Insufficient headroom for this trial")
        proc = sp.Popen(
            [exe, *flags.split(), "--fit-target", "4608"],
            env=dict(os.environ, LLAMA_API_KEY=key),
            creationflags=sp.BELOW_NORMAL_PRIORITY_CLASS,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
        )

        def guard():
            try:
                while not stop.wait(1.5):
                    if free() < 4096 or time.monotonic() - start > 78:
                        break
                else:
                    return
            except Exception:
                pass
            proc.terminate()

        Thread(target=guard, daemon=True).start()
    try:
        if not re.fullmatch("[0-9a-f]{32,48}", key):
            raise RuntimeError("worker startup failed")

        def request(path, data=None):
            req = http.Request(
                base + path,
                data=data,
                headers={
                    "Authorization": "Bearer " + key,
                    "Content-Type": "application/json",
                },
            )
            with client.open(req, timeout=(50 if a.host else 25) if data else 2) as f:
                return json.load(f)

        for _ in range(60):
            try:
                if request("/health").get("status") == "ok":
                    break
            except OSError:
                time.sleep(0.4)
            if proc.poll() is not None:
                raise RuntimeError("worker stopped")
        else:
            raise TimeoutError("startup")
        ready = time.monotonic()
        resp = request("/v1/chat/completions", body)
        choice = resp["choices"][0]
        print(
            json.dumps(
                dict(
                    model=a.model.split("/")[-1],
                    load_s=round(ready - start, 2),
                    answer_s=round(time.monotonic() - ready, 2),
                    tokens=resp["usage"]["completion_tokens"],
                    finish=choice["finish_reason"],
                    answer=choice["message"]["content"],
                ),
                ensure_ascii=True,
            ),
            flush=True,
        )
    finally:
        stop.set()
        if not a.host:
            proc.terminate()
        proc.wait(timeout=65)


if __name__ == "__main__":
    main()
