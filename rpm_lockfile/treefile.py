"""
Find out which packages should be resolved for an rpm-ostree treefile.

Reference: https://coreos.github.io/rpm-ostree/treefile/
"""

import os

import yaml


def read_packages(arch, treefile):
    packages = set()
    with open(treefile) as f:
        data = yaml.safe_load(f)

        include_raw_value = data.get("include", [])
        treefiles_to_include = (
            [include_raw_value]
            if isinstance(include_raw_value, str)
            else include_raw_value
        )

        for path in treefiles_to_include:
            packages.update(
                read_packages(arch, os.path.join(os.path.dirname(treefile), path))
            )

        if arch_include := data.get("arch-include", {}).get(arch):
            packages.update(
                read_packages(
                    arch, os.path.join(os.path.dirname(treefile), arch_include)
                )
            )

        for key in ("packages", f"packages-{arch}"):
            for entry in data.get(key, []):
                packages.update(entry.split())

        for entry in data.get("repo-packages", []):
            # The repo should not be needed, as the packages should be present
            # in only one place.
            for e in entry.get("packages", []):
                packages.update(e.split())

        # TODO conditional-include
        # TODO exclude-packages might be needed here
    return packages
