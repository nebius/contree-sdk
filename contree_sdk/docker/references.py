"""Docker registry reference handling shared by image consumers."""

DOCKER_HUB = "docker.io"


def normalize_registry_url(ref: str) -> str:
    """Normalize a Docker image reference for registry import.

    Returns:
        A `docker://` URL. An existing `docker://` URL is preserved.

    """
    if ref.startswith("docker://"):
        return ref

    parts = ref.split("/")
    if len(parts) == 1:
        registry = DOCKER_HUB
        image_path = f"library/{parts[0]}"
    elif "." in parts[0] or ":" in parts[0]:
        registry = parts[0]
        remaining = "/".join(parts[1:])
        image_path = f"library/{remaining}" if registry == DOCKER_HUB and "/" not in remaining else remaining
    else:
        registry = DOCKER_HUB
        image_path = "/".join(parts)

    last_segment = image_path.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        image_path += ":latest"

    return f"docker://{registry}/{image_path}"
