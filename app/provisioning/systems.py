"""Operating systems that the pinned reinstaller can install."""

# Our id -> (reinstaller arguments, os-release ID, VERSION_ID, label)
SYSTEMS = {
    f"{name}-{version}": ((name, version), name, version, f"{title} {version}")
    for name, title, versions in (
        ("debian", "Debian", ("11", "12", "13")),
        ("ubuntu", "Ubuntu", ("20.04", "22.04", "24.04", "26.04")),
        ("alpine", "Alpine Linux", ("3.22", "3.23", "3.24")),
        ("almalinux", "AlmaLinux", ("8", "9", "10")),
        ("rocky", "Rocky Linux", ("8", "9", "10")),
        ("centos", "CentOS Stream", ("9", "10")),
        ("fedora", "Fedora", ("44", "45")),
    )
    for version in versions
}


def detect(release_id: str, version_id: str) -> str | None:
    """Our id for an os-release pair: rocky 9.5 and rocky 9 are the same."""
    for key, (_, name, version, _) in SYSTEMS.items():
        if release_id == name and (
            version_id == version or version_id.startswith(version + ".")
        ):
            return key
    return None


def label(system: str | None) -> str | None:
    return SYSTEMS[system][3] if system in SYSTEMS else system
