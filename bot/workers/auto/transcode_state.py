"""Checkpoint state shared by preparation, encoding and delivery."""

from dataclasses import dataclass, field


@dataclass(slots=True)
class ResumeState:
    stage: str | None = None
    output: str | None = None
    delivered: set[str] = field(default_factory=set)

    def downgrade(self):
        self.stage = "DOWNLOADED"
        self.output = None
        self.delivered.clear()
