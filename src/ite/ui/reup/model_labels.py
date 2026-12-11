from __future__ import annotations

from rich.cells import cell_len, set_cell_size

BUNDLED_MODEL_DISPLAY_NAMES_BY_MODEL: dict[str, str] = {
    "deepseek-v4": "DeepSeek V4",
    "deepseek-flash": "DeepSeek Flash",
    "deepseek/deepseek-flash": "DeepSeek Flash",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "deepseek/deepseek-v4-pro": "DeepSeek V4 Pro",
    "minimax-m3": "MiniMax M3",
    "minimax/minimax-m3": "MiniMax M3",
    "stealth-ox-alpha": "Stealth OX Alpha",
    "stealth/ox-alpha": "Stealth OX Alpha",
}


def bundled_model_display_label(model_name: str, label: str | None = None) -> str:
    """Return the public UI label for a bundled model without changing its id."""
    normalized_model = str(model_name or "").strip()
    public_name = BUNDLED_MODEL_DISPLAY_NAMES_BY_MODEL.get(normalized_model.lower())
    if public_name:
        return public_name
    return str(label or normalized_model).strip()


def compact_model_label(label: str, width: int) -> str:
    """Fit a model label while keeping its recognizable name and variant visible."""
    if cell_len(label) <= width:
        return label
    if width <= 1:
        return "…" if width == 1 else ""
    name = label.rsplit("/", 1)[-1] or label
    if cell_len(name) <= width:
        return name
    tail_width = min(7, (width - 1) // 3)
    _, separator, variant = name.rpartition(":")
    tail = ""
    if separator and variant and cell_len(separator + variant) <= tail_width:
        tail = separator + variant
    elif tail_width:
        for char in reversed(name):
            if cell_len(char + tail) > tail_width:
                break
            tail = char + tail
    head = set_cell_size(name, width - cell_len(tail) - 1).rstrip()
    return f"{head}…{tail}"


# DeepSeek reasoning-effort levels, 1:1 with the upstream API. `none` disables
# thinking mode entirely; `low` / `high` / `max` enable it at increasing
# effort. The default effort is `high`. (For API compatibility `minimal` is
# accepted upstream and mapped to `low`; `medium`/`xhigh` map to `high`.)
REASONING_LEVELS: list[tuple[str, str, str]] = [
    ("none", "Off", "No extended thinking"),
    ("low", "Low", "Minimal reasoning"),
    ("high", "High", "Deep reasoning"),
    ("max", "Extra High", "Maximum reasoning"),
]

DEFAULT_REASONING_EFFORT = "low"

SUBQ_REASONING_LEVELS = [
    ("low", "Low", "Short answers and faster responses"),
    ("high", "High", "Default for most analysis and agent work"),
    ("max", "Max", "Complex questions and long inputs"),
]


def reasoning_effort_display_label(value: str | None) -> str:
    """Return the human label for a reasoning-effort value (defaults to High)."""
    normalized = str(value or "").strip().lower()
    if normalized == "minimal":
        normalized = "low"
    if normalized in {"xhigh", "medium"}:
        normalized = "high"
    for wire_value, label, _description in REASONING_LEVELS:
        if wire_value == normalized:
            return label
    return "Low"
