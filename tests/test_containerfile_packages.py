"""
Tests for rpm_lockfile.containerfile_packages.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from rpm_lockfile.containerfile_packages import (
    StagePackages,
    analyze_containerfile_stages,
    build_copy_map,
    collect_stage_vars,
    extract_packages_from_file_installs,
    extract_packages_from_scripts,
    resolve_builddep_packages,
    select_stage,
)


def _make_entry(instruction: str, value: str) -> dict:
    """
    Build a minimal DockerfileParser structure entry for testing.
    """
    return {
        "instruction": instruction,
        "value": value,
        "startline": 0,
        "endline": 0,
        "content": "",
    }


class TestCollectStageVars(unittest.TestCase):
    def test_arg_with_default(self):
        entries = [_make_entry("ARG", "GCC_VERSION=12")]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"GCC_VERSION": "12"})

    def test_arg_with_quoted_default(self):
        entries = [_make_entry("ARG", 'GCC_VERSION="12"')]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"GCC_VERSION": "12"})

    def test_arg_without_default(self):
        entries = [_make_entry("ARG", "KERNEL_VERSION")]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {})

    def test_arg_inherits_global(self):
        entries = [_make_entry("ARG", "KERNEL_VERSION")]
        result = collect_stage_vars(entries, inherited_vars={"KERNEL_VERSION": "5.14"})
        self.assertEqual(result, {"KERNEL_VERSION": "5.14"})

    def test_env_with_equals(self):
        entries = [_make_entry("ENV", "LANG=en_US.UTF-8")]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"LANG": "en_US.UTF-8"})

    def test_env_references_arg(self):
        entries = [
            _make_entry("ARG", "GCC_VERSION=12"),
            _make_entry("ENV", "GCC_VERSION=${GCC_VERSION}"),
        ]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"GCC_VERSION": "12"})

    def test_env_with_multiple_assignments(self):
        entries = [
            _make_entry(
                "ENV",
                '__doozer=update __doozer_golang_nvr=golang-1.23.10-16.el8 SUMMARY="Golang builder image"',
            )
        ]
        result = collect_stage_vars(entries)
        self.assertEqual(
            result,
            {
                "__doozer": "update",
                "__doozer_golang_nvr": "golang-1.23.10-16.el8",
                "SUMMARY": "Golang builder image",
            },
        )

    def test_env_with_escaped_space(self):
        entries = [_make_entry("ENV", r"GREETING=hello\ world LANG=en_US.UTF-8")]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"GREETING": "hello world", "LANG": "en_US.UTF-8"})

    def test_env_with_escaped_variable_references(self):
        entries = [
            _make_entry("ENV", "VERSION=1.26"),
            _make_entry("ENV", r"PACKAGE=\$VERSION BRACED=\${VERSION} EXPANDED=$VERSION"),
        ]
        result = collect_stage_vars(entries)
        self.assertEqual(
            result,
            {
                "VERSION": "1.26",
                "PACKAGE": "$VERSION",
                "BRACED": "${VERSION}",
                "EXPANDED": "1.26",
            },
        )

    def test_env_legacy_value_resembling_assignments(self):
        entries = [_make_entry("ENV", "ONE TWO= THREE=world")]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"ONE": "TWO= THREE=world"})

    def test_env_same_instruction_uses_previous_values(self):
        entries = [
            _make_entry("ENV", "abc=hello"),
            _make_entry("ENV", "abc=bye def=$abc"),
            _make_entry("ENV", "ghi=$abc"),
        ]
        result = collect_stage_vars(entries)
        self.assertEqual(result, {"abc": "bye", "def": "hello", "ghi": "bye"})

    def test_malformed_env_logs_warning(self):
        entries = [_make_entry("ENV", 'KEY="unbalanced')]
        with self.assertLogs("rpm_lockfile.containerfile_packages", level="WARNING") as cm:
            result = collect_stage_vars(entries)
        self.assertEqual(result, {})
        self.assertTrue(any("Failed to parse ENV" in line for line in cm.output))


class TestBuildCopyMap(unittest.TestCase):
    def test_copy_file_to_directory(self):
        entries = [_make_entry("COPY", "hack/foo.sh /tmp")]
        result = build_copy_map(entries)
        self.assertEqual(result["/tmp/foo.sh"], "hack/foo.sh")
        self.assertEqual(result["/tmp"], "hack/foo.sh")

    def test_copy_file_to_directory_with_trailing_slash(self):
        entries = [_make_entry("COPY", "hack/foo.sh /tmp/")]
        result = build_copy_map(entries)
        self.assertEqual(result["/tmp/foo.sh"], "hack/foo.sh")

    def test_skips_copy_from(self):
        entries = [_make_entry("COPY", "--from=builder /app/bin /usr/local/bin")]
        result = build_copy_map(entries)
        self.assertEqual(result, {})

    def test_copy_with_chown_flag(self):
        entries = [_make_entry("COPY", "--chown=root:root hack/foo.sh /tmp/")]
        result = build_copy_map(entries)
        self.assertEqual(result["/tmp/foo.sh"], "hack/foo.sh")

    def test_copy_file_rename(self):
        # Both directory-style and rename-style entries are kept since
        # we can't distinguish without container filesystem context
        entries = [_make_entry("COPY", "foo.sh /opt/bar.sh")]
        result = build_copy_map(entries)
        self.assertEqual(result["/opt/bar.sh"], "foo.sh")
        self.assertEqual(result["/opt/bar.sh/foo.sh"], "foo.sh")


class TestExtractPackagesFromFileInstalls(unittest.TestCase):
    def test_xargs_dnf_install_from_file(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            pkg_file = source_dir / "main-packages-list.txt"
            pkg_file.write_text("httpd\npython3-pip\n# comment\nqemu-img\n")
            copy_map = {"/tmp/main-packages-list.txt": "main-packages-list.txt"}

            run_values = [
                "xargs -rtd'\\n' dnf install -y < /tmp/main-packages-list.txt"
            ]
            result, arch_result = extract_packages_from_file_installs(
                run_values, copy_map, source_dir
            )
            self.assertEqual(result, ["httpd", "python3-pip", "qemu-img"])
            self.assertEqual(arch_result, {})

    def test_pipe_to_xargs_install(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            pkg_file = source_dir / "main-packages-list.ocp"
            pkg_file.write_text("httpd\nqemu-img\n# comment\nsqlite\n")
            copy_map = {"/tmp/main-packages-list.ocp": "main-packages-list.ocp"}

            run_values = [
                "grep -vE '^(#|$)' /tmp/main-packages-list.ocp | xargs -rtd'\\n' dnf install -y"
            ]
            result, arch_result = extract_packages_from_file_installs(
                run_values, copy_map, source_dir
            )
            self.assertEqual(result, ["httpd", "qemu-img", "sqlite"])
            self.assertEqual(arch_result, {})

    def test_pipe_with_quoted_env_var_in_path(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            pkg_file = source_dir / "main-packages-list.ocp"
            pkg_file.write_text("coreos-installer\ndosfstools\n")
            copy_map = {"/tmp/main-packages-list.ocp": "main-packages-list.ocp"}

            run_values = [
                "grep -v '^#' \"/tmp/${PKGS_LIST}\" | xargs -rtd'\\n' dnf install -y"
            ]
            result, _ = extract_packages_from_file_installs(
                run_values,
                copy_map,
                source_dir,
                env_vars={"PKGS_LIST": "main-packages-list.ocp"},
            )
            self.assertEqual(result, ["coreos-installer", "dosfstools"])

    def test_arch_suffix_in_filename(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            x86_file = source_dir / "packages-list.ocp-x86_64"
            x86_file.write_text("biosdevname\n")
            copy_map = {"/tmp/packages-list.ocp": "packages-list.ocp"}

            run_values = [
                "grep -vE '^(#|$)' /tmp/${PKGS_LIST}-$(arch) | xargs -rtd'\\n' dnf install -y"
            ]
            result, arch_result = extract_packages_from_file_installs(
                run_values,
                copy_map,
                source_dir,
                env_vars={"PKGS_LIST": "packages-list.ocp"},
                arches=["x86_64", "s390x", "ppc64le", "aarch64"],
            )
            self.assertEqual(result, [])
            self.assertEqual(arch_result.get("x86_64"), ["biosdevname"])


class TestExtractPackagesFromScripts(unittest.TestCase):
    def test_script_via_bash_interpreter(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            script = source_dir / "hack" / "install.sh"
            script.parent.mkdir()
            script.write_text('PKGS="nmap-ncat procps-ng"\ndnf install -y ${PKGS}\n')

            copy_map = {"/tmp/install.sh": "hack/install.sh"}
            run_values = ["/bin/bash /tmp/install.sh"]
            result = extract_packages_from_scripts(
                run_values, source_dir=source_dir, copy_map=copy_map
            )
            self.assertIn("nmap-ncat", result.packages)
            self.assertIn("procps-ng", result.packages)

    def test_direct_script_invocation(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            script = source_dir / "install-deps.sh"
            script.write_text("dnf install -y git\n")

            run_values = ["/src/install-deps.sh"]
            result = extract_packages_from_scripts(run_values, source_dir=source_dir)
            self.assertIn("git", result.packages)

    def test_bare_script_name_resolved_via_copy_map(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            script = source_dir / "prepare-image.sh"
            script.write_text("dnf install -y httpd qemu-img\n")

            copy_map = {"/bin/prepare-image.sh": "prepare-image.sh"}
            run_values = [
                "set -euxo pipefail && prepare-image.sh && rm -f /bin/prepare-image.sh"
            ]
            result = extract_packages_from_scripts(
                run_values, source_dir=source_dir, copy_map=copy_map
            )
            self.assertIn("httpd", result.packages)
            self.assertIn("qemu-img", result.packages)

    def test_arch_specific_packages_from_script(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            script = source_dir / "prepare-efi.sh"
            script.write_text(
                "dnf install -y grub2 dosfstools\n"
                'if [[ "$ARCH" == "x86_64" ]]; then\n'
                "    GRUB_PKG=grub2-efi-x64\n"
                "    SHIM_PKG=shim-x64\n"
                'elif [[ "$ARCH" == "aarch64" ]]; then\n'
                "    GRUB_PKG=grub2-efi-aa64\n"
                "    SHIM_PKG=shim-aa64\n"
                "fi\n"
                'dnf install -y "$GRUB_PKG" "$SHIM_PKG"\n'
            )

            copy_map = {"/bin/prepare-efi.sh": "prepare-efi.sh"}
            run_values = ["prepare-efi.sh redhat"]
            result = extract_packages_from_scripts(
                run_values, source_dir=source_dir, copy_map=copy_map
            )
            self.assertIn("grub2", result.packages)
            self.assertIn("dosfstools", result.packages)
            self.assertEqual(
                result.arch_packages.get("x86_64"), ["grub2-efi-x64", "shim-x64"]
            )
            self.assertEqual(
                result.arch_packages.get("aarch64"), ["grub2-efi-aa64", "shim-aa64"]
            )

    def test_bare_update_in_script_sets_has_update(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            script = source_dir / "install-python-deps-ocp.sh"
            script.write_text("yum update -y\npip install some-package\n")

            run_values = [". /cachi2/cachi2.env && /src/install-python-deps-ocp.sh"]
            result = extract_packages_from_scripts(run_values, source_dir=source_dir)
            self.assertTrue(result.has_update)


class TestAnalyzeContainerfileStages(unittest.TestCase):
    def _write_containerfile(self, tmpdir: str, content: str) -> Path:
        path = Path(tmpdir) / "Dockerfile"
        path.write_text(content)
        return path

    def test_per_stage_extraction(self):
        with TemporaryDirectory() as tmpdir:
            content = (
                "FROM builder AS build\n"
                "RUN dnf install -y gcc nmstate-devel git\n"
                "\n"
                "FROM base-rhel9\n"
                "RUN dnf install -y postgresql-server skopeo\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(len(stages), 2)
            self.assertEqual(stages[0].base_image, "builder")
            self.assertEqual(stages[0].stage_name, "build")
            self.assertEqual(stages[0].packages, ["gcc", "git", "nmstate-devel"])
            self.assertEqual(stages[1].base_image, "base-rhel9")
            self.assertEqual(stages[1].stage_name, "")
            self.assertEqual(stages[1].packages, ["postgresql-server", "skopeo"])

    def test_shell_variable_expansion(self):
        with TemporaryDirectory() as tmpdir:
            content = (
                "FROM base\n"
                'RUN INSTALL_PKGS=" \\\n'
                '      which tar wget hostname" && \\\n'
                "    dnf install -y --nodocs ${INSTALL_PKGS} gpgme && \\\n"
                "    dnf clean all\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(
                stages[0].packages, ["gpgme", "hostname", "tar", "wget", "which"]
            )

    def test_arg_env_variable_resolution(self):
        with TemporaryDirectory() as tmpdir:
            content = (
                "ARG GCC_VERSION=12\n"
                "ARG KERNEL_VERSION\n"
                "FROM base\n"
                "ARG GCC_VERSION\n"
                "ARG KERNEL_VERSION\n"
                "RUN dnf install -y \\\n"
                "    gcc-${GCC_VERSION} \\\n"
                "    gcc-c++-${GCC_VERSION} \\\n"
                "    kernel-devel${KERNEL_VERSION:+-}${KERNEL_VERSION} \\\n"
                "    make\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(
                stages[0].packages, ["gcc-12", "gcc-c++-12", "kernel-devel", "make"]
            )

    def test_arch_conditional_packages(self):
        with TemporaryDirectory() as tmpdir:
            content = (
                "FROM base\n"
                "RUN dnf install -y make && \\\n"
                "    if [ $(arch) = x86_64 ]; then \\\n"
                "    dnf -y install kernel-rt-devel; \\\n"
                "    fi && \\\n"
                "    if [ $(arch) = aarch64 ]; then \\\n"
                "    dnf -y install kernel-64k-devel; \\\n"
                "    fi\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(stages[0].packages, ["make"])
            self.assertEqual(
                stages[0].arch_packages,
                {"aarch64": ["kernel-64k-devel"], "x86_64": ["kernel-rt-devel"]},
            )

    def test_copy_then_bash_script(self):
        with TemporaryDirectory() as tmpdir:
            hack_dir = Path(tmpdir) / "hack"
            hack_dir.mkdir()
            (hack_dir / "install.sh").write_text(
                'INSTALL_PKGS="nmap-ncat procps-ng"\ndnf install -y ${INSTALL_PKGS}\n'
            )
            content = (
                "FROM base\nCOPY hack/install.sh /tmp\nRUN /bin/bash /tmp/install.sh\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path, source_dir=Path(tmpdir))
            self.assertIn("nmap-ncat", stages[0].packages)
            self.assertIn("procps-ng", stages[0].packages)

    def test_script_arch_packages_flow_to_stages(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            (source_dir / "prepare-efi.sh").write_text(
                "dnf install -y grub2 dosfstools\n"
                'if [[ "$ARCH" == "x86_64" ]]; then\n'
                "    GRUB_PKG=grub2-efi-x64\n"
                "    SHIM_PKG=shim-x64\n"
                'elif [[ "$ARCH" == "aarch64" ]]; then\n'
                "    GRUB_PKG=grub2-efi-aa64\n"
                "    SHIM_PKG=shim-aa64\n"
                "fi\n"
                'dnf install -y "$GRUB_PKG" "$SHIM_PKG"\n'
            )
            content = (
                "FROM builder AS build\n"
                "COPY prepare-efi.sh /bin/\n"
                "RUN prepare-efi.sh redhat\n"
                "\n"
                "FROM base-rhel9\n"
                "RUN dnf install -y httpd\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path, source_dir=source_dir)
            self.assertIn("grub2", stages[0].packages)
            self.assertIn("dosfstools", stages[0].packages)
            self.assertEqual(
                stages[0].arch_packages.get("x86_64"), ["grub2-efi-x64", "shim-x64"]
            )
            self.assertEqual(
                stages[0].arch_packages.get("aarch64"), ["grub2-efi-aa64", "shim-aa64"]
            )
            self.assertEqual(stages[1].packages, ["httpd"])

    def test_multi_env_exact_golang_nvr_resolution(self):
        with TemporaryDirectory() as tmpdir:
            content = (
                "FROM base\n"
                'ENV SUMMARY="Golang builder image" VERSION="1.23"\n'
                "ENV __doozer=update __doozer_golang_nvr=golang-1.23.10-16.el8\n"
                'RUN dnf install -y "$__doozer_golang_nvr"\n'
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(stages[0].packages, ["golang-1.23.10-16.el8"])

    def test_detect_update(self):
        with TemporaryDirectory() as tmpdir:
            content = "FROM base\nRUN yum update -y && yum clean all\n"
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path)
            self.assertEqual(stages[0].packages, [])
            self.assertTrue(stages[0].has_update)

    def test_bare_update_in_script_propagates(self):
        with TemporaryDirectory() as tmpdir:
            source_dir = Path(tmpdir)
            (source_dir / "install-python-deps-ocp.sh").write_text(
                "yum update -y\npip install requests==2.28.0\n"
            )
            content = (
                "FROM builder AS build\n"
                "RUN dnf install -y gcc\n"
                "\n"
                "FROM base-rhel9\n"
                "COPY install-python-deps-ocp.sh /src/\n"
                "RUN . /cachi2/cachi2.env && /src/install-python-deps-ocp.sh\n"
            )
            path = self._write_containerfile(tmpdir, content)
            stages = analyze_containerfile_stages(path, source_dir=source_dir)
            self.assertFalse(stages[0].has_update)
            self.assertTrue(stages[1].has_update)


class TestSelectStage(unittest.TestCase):
    def _make_stages(self) -> list[StagePackages]:
        return [
            StagePackages(
                base_image="builder", stage_name="build", packages=["gcc", "make"]
            ),
            StagePackages(
                base_image="registry.redhat.io/ubi9/ubi:latest",
                stage_name="runtime",
                packages=["httpd"],
            ),
            StagePackages(base_image="base-rhel9", stage_name="", packages=["skopeo"]),
        ]

    def test_default_returns_last_stage(self):
        stages = self._make_stages()
        result = select_stage(stages)
        self.assertEqual(result.packages, ["skopeo"])

    def test_stage_num_selects_correct_stage(self):
        stages = self._make_stages()
        result = select_stage(stages, stage_num=1)
        self.assertEqual(result.packages, ["gcc", "make"])
        result = select_stage(stages, stage_num=2)
        self.assertEqual(result.packages, ["httpd"])

    def test_stage_num_out_of_range_returns_none(self):
        stages = self._make_stages()
        result = select_stage(stages, stage_num=5)
        self.assertIsNone(result)

    def test_stage_name_selects_correct_stage(self):
        stages = self._make_stages()
        result = select_stage(stages, stage_name="build")
        self.assertEqual(result.packages, ["gcc", "make"])
        result = select_stage(stages, stage_name="runtime")
        self.assertEqual(result.packages, ["httpd"])

    def test_stage_name_no_match_returns_none(self):
        stages = self._make_stages()
        result = select_stage(stages, stage_name="nonexistent")
        self.assertIsNone(result)

    def test_image_pattern_selects_correct_stage(self):
        stages = self._make_stages()
        result = select_stage(stages, image_pattern=r"ubi9")
        self.assertEqual(result.packages, ["httpd"])

    def test_image_pattern_no_match_returns_none(self):
        stages = self._make_stages()
        result = select_stage(stages, image_pattern=r"centos")
        self.assertIsNone(result)

    def test_empty_stages_returns_none(self):
        result = select_stage([])
        self.assertIsNone(result)


class TestResolveBuilddepPackages(unittest.TestCase):
    def test_from_srpm(self):
        """
        resolve_builddep_packages should extract BuildRequires from
        matching SRPMs via rpm -qpR.
        """
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            srpm = tmp_path / "pkcs11-helper-1.26.0-3.el8.src.rpm"
            srpm.touch()

            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(
                    returncode=0,
                    stdout="gcc\nopenssl-devel\nrpmlib(CompressedFileNames)\n/usr/bin/perl\npython3dist(setuptools)\npkgconfig(libcrypto)\nmake\n",
                    stderr="",
                )
                result = resolve_builddep_packages(["pkcs11-helper*"], tmp_path)

            self.assertEqual(
                result,
                {
                    "gcc",
                    "openssl-devel",
                    "/usr/bin/perl",
                    "python3dist(setuptools)",
                    "pkgconfig(libcrypto)",
                    "make",
                },
            )
            mock_run.assert_called_once()

    def test_spec_files_not_supported(self):
        """
        Spec files are not supported because rpmspec resolves macros
        using host definitions. Only SRPMs should be processed.
        """
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            spec = tmp_path / "pkcs11-helper.spec"
            spec.touch()

            with patch("subprocess.run") as mock_run:
                result = resolve_builddep_packages(["pkcs11-helper*"], tmp_path)

            self.assertEqual(result, set())
            mock_run.assert_not_called()

    def test_no_match(self):
        """
        When no SRPM matches, resolve_builddep_packages should return
        empty set.
        """
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            result = resolve_builddep_packages(["nonexistent*"], tmp_path)
            self.assertEqual(result, set())


class TestFileIndirections(unittest.TestCase):
    def _write(self, tmpdir: str, name: str, content: str) -> Path:
        path = Path(tmpdir) / name
        path.write_text(content)
        return path

    def test_reinstall_from_file_indirection(self):
        with TemporaryDirectory() as tmpdir:
            self._write(tmpdir, "missing-docs", "tzdata\nbash\n")
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "COPY missing-docs /\n"
                "RUN dnf -y reinstall $(</missing-docs)\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].reinstall_targets, ["bash", "tzdata"])
            self.assertEqual(stages[0].packages, [])

    def test_install_from_file_indirection_skips_comments(self):
        with TemporaryDirectory() as tmpdir:
            self._write(
                tmpdir,
                "packages.txt",
                "# comment\n\npkg-one\npkg-two\n",
            )
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "COPY packages.txt /tmp/\n"
                "RUN dnf -y install $(</tmp/packages.txt)\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].packages, ["pkg-one", "pkg-two"])

    def test_upgrade_from_file_indirection(self):
        with TemporaryDirectory() as tmpdir:
            self._write(tmpdir, "pkgs", "pkg-up\n")
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "COPY pkgs /\n"
                "RUN dnf -y upgrade $(</pkgs)\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].update_targets, ["pkg-up"])

    def test_indirection_with_variable_in_path(self):
        with TemporaryDirectory() as tmpdir:
            self._write(tmpdir, "pkgs.txt", "pkg-var\n")
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "ENV PKG_FILE=pkgs.txt\n"
                "COPY pkgs.txt /\n"
                "RUN dnf -y install $(</${PKG_FILE})\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].packages, ["pkg-var"])

    def test_unresolvable_indirection_is_ignored(self):
        with TemporaryDirectory() as tmpdir:
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "RUN dnf -y install $(</not/copied/anywhere) pkg-plain\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            # The unresolved token is dropped, other packages remain.
            self.assertEqual(stages[0].packages, ["pkg-plain"])

    def test_indirection_in_arch_conditional(self):
        with TemporaryDirectory() as tmpdir:
            self._write(tmpdir, "pkgs-x86", "pkg-x86-only\n")
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "COPY pkgs-x86 /\n"
                "RUN if [ \"$(arch)\" = \"x86_64\" ]; then "
                "dnf -y install $(</pkgs-x86); fi\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64", "aarch64"]
            )
            self.assertEqual(stages[0].packages, [])
            self.assertEqual(stages[0].arch_packages, {"x86_64": ["pkg-x86-only"]})

    def test_indirection_in_script(self):
        with TemporaryDirectory() as tmpdir:
            self._write(tmpdir, "pkgs.txt", "pkg-from-script\n")
            self._write(
                tmpdir,
                "install.sh",
                "#!/bin/sh\ndnf -y install $(</pkgs.txt)\n",
            )
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "COPY install.sh pkgs.txt /\n"
                "RUN /install.sh\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].packages, ["pkg-from-script"])

    def test_indirection_resolves_via_basename_fallback(self):
        with TemporaryDirectory() as tmpdir:
            # No COPY instruction: the path is resolved by looking for
            # the basename directly in the source directory.
            self._write(tmpdir, "pkgs.txt", "pkg-fallback\n")
            path = self._write(
                tmpdir,
                "Dockerfile",
                "FROM base\n"
                "RUN dnf -y install $(</somewhere/else/pkgs.txt)\n",
            )
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertEqual(stages[0].packages, ["pkg-fallback"])


class TestStagePackagesMergeArchReinstall(unittest.TestCase):
    def test_merge_combines_arch_reinstall_targets(self):
        a = StagePackages(reinstall_targets=["common"], arch_reinstall_targets={"x86_64": ["pkg-a"]})
        b = StagePackages(arch_reinstall_targets={"x86_64": ["pkg-b"], "aarch64": ["pkg-c"]})
        merged = a.merge(b)
        self.assertEqual(
            merged.arch_reinstall_targets,
            {"x86_64": ["pkg-a", "pkg-b"], "aarch64": ["pkg-c"]},
        )
        self.assertEqual(merged.reinstall_targets, ["common"])


class TestBareUpdatePropagatesToStage(unittest.TestCase):
    def test_distro_sync_in_run_sets_has_update(self):
        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "Dockerfile"
            path.write_text("FROM base\nRUN dnf -y distro-sync\n")
            stages = analyze_containerfile_stages(
                path, source_dir=Path(tmpdir), arches=["x86_64"]
            )
            self.assertTrue(stages[0].has_update)
