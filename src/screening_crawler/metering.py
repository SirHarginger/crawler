"""What one crawl run cost the websites it visited, and what it brought back: requests, bytes
in and out, response codes, failed attempts, and the time spent waiting for a website's turn
(traffic.py) or for its answers. Kept on the run record (`CrawlRun.traffic`) so an operator can
see that the crawler is working and how hard it works each website.

Bytes are measured at the HTTP layer the crawler controls: the request line and headers sent,
and the response headers and body received (a body is counted as delivered, after any
transport decompression). TLS and TCP overhead are not counted.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class TrafficMeter:
    requests: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    failed_attempts: int = 0
    waiting_seconds: float = 0.0
    fetching_seconds: float = 0.0
    status_classes: Counter[str] = field(default_factory=Counter)
    hosts: dict[str, dict[str, int]] = field(default_factory=dict)

    def sent(self, host: str, request_bytes: int) -> None:
        self.requests += 1
        self.bytes_out += request_bytes
        entry = self.hosts.setdefault(host, {"requests": 0, "bytes_in": 0})
        entry["requests"] += 1

    def received(self, host: str, status: int, response_bytes: int) -> None:
        self.bytes_in += response_bytes
        self.status_classes[f"{status // 100}xx"] += 1
        self.hosts.setdefault(host, {"requests": 0, "bytes_in": 0})["bytes_in"] += response_bytes

    def failed(self) -> None:
        self.failed_attempts += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "failed_attempts": self.failed_attempts,
            "waiting_seconds": round(self.waiting_seconds, 3),
            "fetching_seconds": round(self.fetching_seconds, 3),
            "status_classes": dict(sorted(self.status_classes.items())),
            "hosts": {host: dict(values) for host, values in sorted(self.hosts.items())},
        }


def request_size(method: str, url: str, headers: dict[str, str]) -> int:
    """The bytes of a request line and its headers, as sent on the wire (HTTP/1.1)."""
    line = f"{method} {url} HTTP/1.1\r\n"
    return len(line.encode()) + sum(len(f"{k}: {v}\r\n".encode()) for k, v in headers.items()) + 2


def headers_size(headers: dict[str, str]) -> int:
    return sum(len(f"{k}: {v}\r\n".encode()) for k, v in headers.items()) + 2
