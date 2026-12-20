"""Task memory: short facts learned while working (memory.md next to the plan)."""

from __future__ import annotations

from pathlib import Path

from .plan import redact


class Memory:
    def __init__(self, path: Path | None, max_items: int = 40):
        self.path = path
        self.max_items = max_items
        self.items: list[str] = []
        if path and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("- "):
                    self.items.append(line[2:])

    def add(self, fact: str) -> None:
        fact = redact(" ".join(fact.split()))
        if not fact or fact in self.items:
            return
        self.items.append(fact[:300])
        self.items = self.items[-self.max_items:]
        self.save()

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("# Memory\n\n" + "".join(f"- {i}\n" for i in self.items), encoding="utf-8")

    def render(self) -> str:
        return "\n".join(f"- {i}" for i in self.items) if self.items else "(nothing yet)"
