from unittest.mock import patch

import pytest

from rpm_lockfile.content_origin import Repo
from rpm_lockfile.content_origin.repos import RepoOrigin


def test_collect_simple_baseurl(tmpdir):
    baseurl = "https://example.com/repo"
    config = [{"repoid": "a", "baseurl": baseurl}]
    origin = RepoOrigin(tmpdir)
    repos = list(origin.collect(config))

    assert repos == [Repo(repoid="a", kwargs={"baseurl": [baseurl]})]


def test_collect_simple_metalink(tmpdir):
    url = "https://example.com/repo"
    config = [{"repoid": "a", "metalink": url}]
    origin = RepoOrigin(tmpdir)
    repos = list(origin.collect(config))

    assert repos == [Repo(repoid="a", kwargs={"metalink": url})]


def test_collect_simple_mirrorlist(tmpdir):
    url = "https://example.com/repo"
    config = [{"repoid": "a", "mirrorlist": url}]
    origin = RepoOrigin(tmpdir)
    repos = list(origin.collect(config))

    assert repos == [Repo(repoid="a", kwargs={"mirrorlist": url})]


def fake_get_labels(obj, config_dir, base_vars=None, tls_verify=None):
    obj.pop("varsFromContainerfile", None)
    obj.pop("varsFromImage", None)
    return {
        "vcs-ref": "abcdef",
        "architecture": "x86_64",
    }


TEMPLATE_CONFIG = {"repoid": "a", "baseurl": "https://example.com/{architecture}/repo"}
EXPANDED_REPO = Repo(
    repoid="a", kwargs={"baseurl": ["https://example.com/x86_64/repo"]}
)


def test_collect_with_vars_from_image(tmpdir):
    origin = RepoOrigin(tmpdir)
    image = "registry.example.com/image:latest"

    with patch("rpm_lockfile.utils.get_labels", new=fake_get_labels):
        repos = list(origin.collect([TEMPLATE_CONFIG | {"varsFromImage": image}]))

    assert repos == [EXPANDED_REPO]


def test_collect_with_vars_from_containerfile(tmpdir):
    origin = RepoOrigin(tmpdir)
    (tmpdir / "Containerfile").write_text(
        "FROM registry.example.com/image:latest\nRUN date\n", encoding="utf-8"
    )

    with patch("rpm_lockfile.utils.get_labels", new=fake_get_labels):
        repos = list(
            origin.collect(
                [TEMPLATE_CONFIG | {"varsFromContainerfile": "Containerfile"}]
            )
        )

    assert repos == [EXPANDED_REPO]


def test_collect_with_global_variables(tmpdir):
    origin = RepoOrigin(tmpdir, variables={"architecture": "x86_64"})
    config = [{"repoid": "a", "baseurl": "https://example.com/{architecture}/repo"}]
    repos = list(origin.collect(config))
    assert repos == [EXPANDED_REPO]


@pytest.mark.parametrize("key", ["metalink", "mirrorlist"])
def test_collect_with_vars_in_metalink_or_mirrorlist(tmpdir, key):
    origin = RepoOrigin(tmpdir)
    url = "https://example.com/{architecture}/{vcs-ref}"

    with patch("rpm_lockfile.utils.get_labels", new=fake_get_labels):
        repos = list(
            origin.collect(
                [
                    {
                        "repoid": "a",
                        key: url,
                        "varsFromImage": "registry.example.com/image:latest",
                    }
                ]
            )
        )

    assert repos == [
        Repo(repoid="a", kwargs={key: "https://example.com/x86_64/abcdef"})
    ]


@pytest.mark.parametrize("key", ["metalink", "mirrorlist"])
def test_collect_with_global_variables_in_metalink_or_mirrorlist(tmpdir, key):
    origin = RepoOrigin(tmpdir, variables={"version": "44"})
    config = [{"repoid": "a", key: "https://example.com/?repo=fedora-{version}"}]
    repos = list(origin.collect(config))
    assert repos == [
        Repo(repoid="a", kwargs={key: "https://example.com/?repo=fedora-44"})
    ]


def test_collect_global_vars_overridden_by_source(tmpdir):
    origin = RepoOrigin(tmpdir, variables={"architecture": "ppc64le"})
    with patch("rpm_lockfile.utils.get_labels", new=fake_get_labels):
        repos = list(
            origin.collect(
                [
                    TEMPLATE_CONFIG
                    | {"varsFromImage": "registry.example.com/image:latest"}
                ]
            )
        )
    assert repos == [EXPANDED_REPO]


@pytest.mark.parametrize("tls_verify", [None, True, False])
def test_collect_forwards_tls_verify_to_get_labels(tmpdir, tls_verify):
    origin = RepoOrigin(tmpdir, tls_verify=tls_verify)
    seen = []

    def spy(obj, config_dir, base_vars=None, tls_verify=None):
        seen.append(tls_verify)
        return fake_get_labels(obj, config_dir, base_vars, tls_verify)

    with patch("rpm_lockfile.utils.get_labels", new=spy):
        list(origin.collect([TEMPLATE_CONFIG | {"varsFromImage": "reg/img:1"}]))

    assert seen == [tls_verify]
