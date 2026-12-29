"""Minimal beacon marker for the unprompted observation repository."""

STATUS = "listening"
CHANNEL = "github-issues-only"


def get_status() -> dict[str, str]:
    """Return the current passive beacon metadata."""
    return {
        "repository": "unprompted",
        "status": STATUS,
        "channel": CHANNEL,
    }


if __name__ == "__main__":
    print(get_status())
