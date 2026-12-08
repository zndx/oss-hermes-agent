"""Node's version probe has to see the host C++ library.

Devenv puts gcc 15's libstdc++ on LD_LIBRARY_PATH. That library needs glibc
2.38. This host's libc is 2.35, so ``node --version`` dies before the web UI
can build. Official Node is fine with the host C++ library. The override
lives here so ``pm/packages.py`` stays inside its line cap.
"""

from __future__ import annotations


class HostLibstdcxxProbe:
    def _probe_env(self) -> dict:
        from hermes_cli.source_build import prefer_host_libstdcxx

        return prefer_host_libstdcxx(super()._probe_env())
