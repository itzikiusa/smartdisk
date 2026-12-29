#!/usr/bin/env python3
"""Measure type-check feedback in a fresh project snapshot, including real compiler errors."""
import json
import resource
import shutil
import subprocess
import time

from run import Build, GIB, check_online, main, require, revision


def validate(output, code, fresh, expected_error=None):
    events = [json.loads(line) for line in output.splitlines()]
    complete = [e["success"] for e in events if e["reason"] == "build-finished"]
    success = expected_error is None
    require(code == (0 if success else 101) and complete == [success], "unexpected check outcome")
    emitted = [e for e in events if e["reason"] == "compiler-artifact" and
               e["target"]["name"] == "ottod" and "bin" in e["target"]["kind"]]
    errors = [e["message"]["message"] for e in events if e["reason"] == "compiler-message" and
              e["message"]["level"] == "error"]
    if success:
        require(not errors and len(emitted) == 1 and emitted[0]["fresh"] == fresh,
                "unexpected reuse of a checked target")
    else:
        require(not emitted and errors == [expected_error], "unexpected diagnostic")


class Feedback(Build):
    def check(self, phase, *, fresh=False, error=None):
        require(shutil.disk_usage(self.work).free >= 32 * GIB, "less than 32 GiB free")
        if self.tool:
            check_online(self.store)
        cmd = [self.args.cargo, "check", "-p", "ottod", "--bin", "ottod", "--locked", "--offline",
               "-j", str(self.args.jobs), "--message-format=json"]
        # Keep compiler diagnostics and local paths out of the public report.
        with self.log.open("ab") as log:
            usage = resource.getrusage(resource.RUSAGE_CHILDREN)
            start = time.perf_counter()
            result = subprocess.run(cmd, cwd=self.src, env=self.env, stdout=subprocess.PIPE, stderr=log)
            seconds = time.perf_counter() - start
            done = resource.getrusage(resource.RUSAGE_CHILDREN)
            log.write(result.stdout)
        validate(result.stdout, result.returncode, fresh, error)
        self.record(phase, seconds=seconds, user_seconds=done.ru_utime - usage.ru_utime,
                    system_seconds=done.ru_stime - usage.ru_stime, verified=True,
                    fresh=fresh, diagnostic=bool(error))

    def workload(self):
        self.check("cold")
        self.snapshot("built")
        for i in range(self.args.edits):
            edited = revision(self.original, f"edit-{i}")
            self.entry.write_text(edited)
            self.check("edit")
            self.check("warm", fresh=True)
            token = f"smartdisk-expected-error-{i}"
            self.entry.write_text(edited + f'\ncompile_error!("{token}");\n')
            self.check("diagnostic", error=token)
            self.entry.write_text(edited)
            self.check("correct")
        self.entry.write_text(self.original)
        self.check("restore")

    def check_reopen(self):
        self.check("recheck", fresh=True)

    def run(self):
        result = super().run()
        result["layout"] = "check-only"
        return result


if __name__ == "__main__":
    main(Feedback)
