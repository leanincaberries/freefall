"""Task memory (memory.md next to the plan).

Two kinds of entries, kept apart because they deserve different trust:
- user: what the user said (answers, corrections). These may steer the task.
- worker: what workers reported. This comes from the screen, so it is information only.
"""

from __future__ import annotations

from pathlib import Path

from .plan import redact

SOURCES = ("user", "worker")


class Memory:
    def __init__(self, path: Path | None, max_items: int = 40):
        self.path = path
        self.max_items = max_items
        self.items: list[tuple[str, str]] = []  # (source, text)
        if path and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                for src in SOURCES:
                    if line.startswith(f"- [{src}] "):
                        self.items.append((src, line[len(src) + 5:]))

    def add(self, fact: str, source: str = "worker") -> None:
        if source not in SOURCES:
            raise ValueError(source)
        fact = redact(" ".join(fact.split()))[:300]
        if not fact or (source, fact) in self.items:
            return
        self.items.append((source, fact))
        self.items = self.items[-self.max_items:]
        self.save()

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("# Memory\n\n" + "".join(f"- [{s}] {t}\n" for s, t in self.items), encoding="utf-8")

    def render(self, source: str | None = None) -> str:
        lines = [f"- {t}" for s, t in self.items if source is None or s == source]
        return "\n".join(lines) if lines else "(nothing yet)"
