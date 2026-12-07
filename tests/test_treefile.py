import textwrap

import pytest
import yaml

from rpm_lockfile import treefile


def _write(directory, name, content):
    """Write a treefile. The content is either YAML text, or data to be
    serialized to YAML.
    """
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(textwrap.dedent(content))
    else:
        path.write_text(yaml.safe_dump(content))
    return path


def test_packages(tmp_path):
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        packages:
          - foo
          - bar baz
        packages-x86_64:
          - x86-only
        packages-aarch64:
          - aarch64-only
        repo-packages:
          - repo: some-repo
            packages:
              - from-repo another-from-repo
        """,
    )

    tf = treefile.load(path, "x86_64")

    assert tf.packages == {
        "foo",
        "bar",
        "baz",
        "x86-only",
        "from-repo",
        "another-from-repo",
    }
    assert tf.exclude_packages == set()
    assert tf.recommends is None


@pytest.mark.parametrize("include", ["base.yaml", ["base.yaml"]])
def test_include(tmp_path, include):
    _write(tmp_path, "sub/base.yaml", "include: nested.yaml\npackages: [base]\n")
    _write(tmp_path, "sub/nested.yaml", "packages: [nested]\n")
    path = _write(
        tmp_path, "sub/treefile.yaml", {"packages": ["top"], "include": include}
    )

    assert treefile.load(path, "x86_64").packages == {"top", "base", "nested"}


@pytest.mark.parametrize(
    "basearch,expected",
    [
        ("x86_64", {"common", "x86"}),
        ("aarch64", {"common", "aarch64-a", "aarch64-b"}),
        ("s390x", {"common"}),
    ],
)
def test_arch_include(tmp_path, basearch, expected):
    _write(tmp_path, "x86.yaml", "packages: [x86]\n")
    _write(tmp_path, "aarch64-a.yaml", "packages: [aarch64-a]\n")
    _write(tmp_path, "aarch64-b.yaml", "packages: [aarch64-b]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        packages: [common]
        arch-include:
          x86_64: x86.yaml
          aarch64:
            - aarch64-a.yaml
            - aarch64-b.yaml
        """,
    )

    assert treefile.load(path, basearch).packages == expected


@pytest.mark.parametrize(
    "files,loop",
    [
        # A treefile that includes itself.
        (
            {"treefile.yaml": "arch-include:\n  x86_64: treefile.yaml\n"},
            ["treefile.yaml", "treefile.yaml"],
        ),
        # The loop does not have to start at the top-level treefile, and the
        # same file can be referenced by a different path.
        (
            {
                "treefile.yaml": "include: sub/a.yaml\n",
                "sub/a.yaml": """
                    conditional-include:
                      - if: basearch == "x86_64"
                        include: b.yaml
                    """,
                "sub/b.yaml": "include: ../sub/a.yaml\n",
            },
            ["sub/a.yaml", "sub/b.yaml", "sub/../sub/a.yaml"],
        ),
    ],
)
def test_include_loop(tmp_path, files, loop):
    for name, content in files.items():
        _write(tmp_path, name, content)

    with pytest.raises(RuntimeError) as excinfo:
        treefile.load(tmp_path / "treefile.yaml", "x86_64")

    chain = " -> ".join(str(tmp_path / name) for name in loop)
    assert str(excinfo.value) == f"Include loop detected: {chain}"


def test_include_same_file_twice(tmp_path):
    # Including the same file from two places is not a loop.
    _write(tmp_path, "common.yaml", "packages: [common]\n")
    _write(tmp_path, "a.yaml", "include: common.yaml\npackages: [a]\n")
    _write(tmp_path, "b.yaml", "include: common.yaml\npackages: [b]\n")
    path = _write(tmp_path, "treefile.yaml", "include: [a.yaml, b.yaml]\n")

    assert treefile.load(path, "x86_64").packages == {"a", "b", "common"}


@pytest.mark.parametrize(
    "condition,expected",
    [
        ('basearch == "x86_64"', True),
        ('basearch == "s390x"', False),
        ('basearch != "s390x"', True),
        ("releasever == 35", True),
        ("releasever != 35", False),
        ("releasever < 35", False),
        ("releasever <= 35", True),
        ("releasever > 35", False),
        ("releasever >= 35", True),
        ("releasever >= 36", False),
        ("mynum == 5", True),
        ("mytrue == true", True),
        ("mytrue != true", False),
        ("myfalse == false", True),
        ('mystr == "dodo"', True),
        ('mystr == "dada"', False),
        ('myempty == ""', True),
        ('  mystr=="dodo"  ', True),
        (["mynum == 5", 'mystr == "dodo"', "releasever == 35"], True),
        (["mynum == 5", 'mystr == "dada"', "releasever == 35"], False),
    ],
)
def test_conditional_include(tmp_path, condition, expected):
    _write(tmp_path, "included.yaml", "packages: [included]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        {
            "releasever": 35,
            "variables": {
                "mynum": 5,
                "mytrue": True,
                "myfalse": False,
                "mystr": "dodo",
                "myempty": "",
            },
            "packages": ["top"],
            "conditional-include": [{"if": condition, "include": "included.yaml"}],
        },
    )

    packages = treefile.load(path, "x86_64").packages

    assert packages == ({"top", "included"} if expected else {"top"})


def test_conditional_include_list_and_inline(tmp_path):
    _write(tmp_path, "a.yaml", "packages: [a]\n")
    _write(tmp_path, "b.yaml", "packages: [b]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        variables:
          enabled: true
        conditional-include:
          - if: enabled == true
            include:
              - a.yaml
              - b.yaml
          - if: enabled == true
            include:
              packages:
                - inlined
              packages-x86_64:
                - inlined-x86
          - if: enabled == false
            include:
              packages:
                - not-inlined
        """,
    )

    assert treefile.load(path, "x86_64").packages == {
        "a",
        "b",
        "inlined",
        "inlined-x86",
    }


def test_conditional_include_not_met_does_not_read_file(tmp_path):
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        packages: [top]
        conditional-include:
          - if: basearch == "s390x"
            include: does-not-exist.yaml
        """,
    )

    assert treefile.load(path, "x86_64").packages == {"top"}


def test_releasever_string(tmp_path):
    _write(tmp_path, "included.yaml", "packages: [included]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        releasever: "35"
        conditional-include:
          - if: releasever == "35"
            include: included.yaml
        """,
    )

    assert treefile.load(path, "x86_64").packages == {"included"}


def test_variables_are_visible_in_included_files(tmp_path):
    # The value defined by the including treefile takes precedence over the
    # one in the included file.
    _write(
        tmp_path,
        "child.yaml",
        """
        variables:
          stream: "development"
          child_only: true
        conditional-include:
          - if: releasever == 42
            include: releasever.yaml
          - if: stream == "stable"
            include: stable.yaml
          - if: stream == "development"
            include: development.yaml
          - if: child_only == true
            include: child-only.yaml
        """,
    )
    _write(tmp_path, "releasever.yaml", "packages: [releasever]\n")
    _write(tmp_path, "stable.yaml", "packages: [stable]\n")
    _write(tmp_path, "development.yaml", "packages: [development]\n")
    _write(tmp_path, "child-only.yaml", "packages: [child-only]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        releasever: 42
        variables:
          stream: "stable"
        include: child.yaml
        """,
    )

    assert treefile.load(path, "x86_64").packages == {
        "releasever",
        "stable",
        "child-only",
    }


@pytest.mark.parametrize(
    "condition,message",
    [
        ("garbage", "invalid condition"),
        (5, "invalid condition"),
        ("myvar == garbage", "invalid condition"),
        ("myvar garbage true", "invalid operator 'garbage'"),
        ("releasever>=35", "invalid operator '>=3'"),
        ("undefined == true", "undefined variable 'undefined'"),
        ("mystr > 8", "can not be compared"),
        ("mynum == true", "can not be compared"),
        ("mybool == 1", "can not be compared"),
        ('mybool == "true"', "can not be compared"),
        ("mybool <= true", "can only compare numbers"),
        ('mystr < "abc"', "can only compare numbers"),
        # A mistake is reported even if an earlier condition is not met.
        (["mybool == false", "undefined == true"], "undefined variable"),
    ],
)
def test_invalid_condition(tmp_path, condition, message):
    path = _write(
        tmp_path,
        "treefile.yaml",
        {
            "variables": {"mystr": "str", "mynum": 1, "mybool": True},
            "conditional-include": [
                {"if": condition, "include": "does-not-exist.yaml"}
            ],
        },
    )

    with pytest.raises(RuntimeError, match=message):
        treefile.load(path, "x86_64")


@pytest.mark.parametrize(
    "conditional_include,message",
    [
        (
            {"if": 'basearch == "x86_64"', "include": "a.yaml"},
            "conditional-include must be a list",
        ),
        (["a.yaml"], "entry must be a mapping"),
        ([{"if": 'basearch == "x86_64"'}], "entry must be a mapping"),
        ([{"include": "a.yaml"}], "entry must be a mapping"),
    ],
)
def test_invalid_conditional_include(tmp_path, conditional_include, message):
    path = _write(
        tmp_path, "treefile.yaml", {"conditional-include": conditional_include}
    )

    with pytest.raises(RuntimeError, match=message):
        treefile.load(path, "x86_64")


@pytest.mark.parametrize("name", ["basearch", "releasever"])
def test_reserved_variable(tmp_path, name):
    path = _write(tmp_path, "treefile.yaml", f"variables:\n  {name}: foo\n")

    with pytest.raises(RuntimeError, match=f"reserved variable '{name}'"):
        treefile.load(path, "x86_64")


def test_exclude_packages(tmp_path):
    _write(tmp_path, "base.yaml", "packages: [base]\nexclude-packages: [python3]\n")
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        include: base.yaml
        packages: [top]
        exclude-packages:
          - perl
        conditional-include:
          - if: basearch == "x86_64"
            include:
              exclude-packages:
                - kernel-debug
        """,
    )

    tf = treefile.load(path, "x86_64")

    assert tf.packages == {"top", "base"}
    assert tf.exclude_packages == {"perl", "python3", "kernel-debug"}


@pytest.mark.parametrize(
    "top,included,expected",
    [
        (None, None, None),
        (None, False, False),
        (None, True, True),
        (True, False, True),
        (False, True, False),
    ],
)
def test_recommends(tmp_path, top, included, expected):
    top_data = {"include": "base.yaml"}
    if top is not None:
        top_data["recommends"] = top
    included_data = {"packages": ["base"]}
    if included is not None:
        included_data["recommends"] = included
    path = _write(tmp_path, "treefile.yaml", top_data)
    _write(tmp_path, "base.yaml", included_data)

    assert treefile.load(path, "x86_64").recommends is expected


@pytest.mark.parametrize(
    "entry,expected",
    [
        ("foobar", ["foobar"]),
        ("foobar quuz corge", ["foobar", "quuz", "corge"]),
        ("'foobar >= 1.0'", ["foobar >= 1.0"]),
        (
            "'foobar >= 1.0' 'quuz < 0.5' 'corge > 2'",
            ["foobar >= 1.0", "quuz < 0.5", "corge > 2"],
        ),
        (
            "corge 'foobar >= 1.1' baz-package 'quuz < 0.0.1'",
            ["corge", "foobar >= 1.1", "baz-package", "quuz < 0.0.1"],
        ),
    ],
)
def test_split_packages(entry, expected):
    assert treefile.split_packages(entry) == expected


@pytest.mark.parametrize(
    "entry",
    ["foobar >= 1.0'", "'foobar >= 1.0 baz-package", "'foobar >= 1.0' quuz' corge"],
)
def test_split_packages_unterminated_quote(entry):
    with pytest.raises(RuntimeError, match="Missing terminating quote"):
        treefile.split_packages(entry)


def test_quoted_package_with_version(tmp_path):
    path = _write(
        tmp_path,
        "treefile.yaml",
        """
        packages:
          - "'podman >= 4.1' skopeo"
          - buildah
        """,
    )

    assert treefile.load(path, "x86_64").packages == {
        "podman >= 4.1",
        "skopeo",
        "buildah",
    }
