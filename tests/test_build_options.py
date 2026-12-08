"""Registered build presets and caller idf.py options (fixed grammar, never a shell)."""

import os
from pathlib import Path

import pytest
from test_build_variant import Harness

from esp_device_broker import build_options
from esp_device_broker.config import BuildPreset, BuildProject
from esp_device_broker.models import PrepareRequest, TestName
from esp_device_broker.plan_approval import PlanApprovals
from esp_device_broker.public_reasons import PUBLIC_REASON_CODES
from esp_device_broker.registration_digest import project_digest

CORES3 = [
    "-C",
    "firmware/next",
    "-D",
    "SDKCONFIG_DEFAULTS=sdkconfig.defaults;sdkconfig.defaults.cores3",
]
QEMU = [
    "-C",
    "firmware/next",
    "-D",
    "SDKCONFIG_DEFAULTS=sdkconfig.defaults;sdkconfig.defaults.qemu",
]


# ------------------------------------------------------------------------ grammar


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["-C", "firmware/next"],
        CORES3,
        ["-D", "SDKCONFIG_DEFAULTS=sdkconfig.defaults"],
        ["-D", "BOARD=cores3", "-D", "Feature_Level=2"],
        ["-D", "LABEL=a b,c:d+e=f@g.h-i"],
    ],
)
def test_grammar_accepts_project_dir_defaults_and_plain_definitions(args):
    build_options.parse(args)


@pytest.mark.parametrize(
    "args",
    [
        ["flash"],
        ["build"],
        ["-p", "COM9"],
        ["-C"],
        ["-C", "a", "-C", "b"],
        ["-C", "../outside"],
        ["-C", "a/../b"],
        ["-C", "./a"],
        ["-C", "C:/abs"],
        ["-C", "/abs"],
        ["-C", "a\\b"],
        ["-C", "a//b"],
        ["-Dname=value"],
        ["-D", "NOEQUALS"],
        ["-D", "1BAD=x"],
        ["-D", "CMAKE_C_COMPILER_LAUNCHER=calc"],
        ["-D", "cmake_project_include=x"],
        ["-D", "IDF_PATH=x"],
        ["-D", "ESP_ROM_ELF_DIR=x"],
        ["-D", "CCACHE_ENABLE=0"],
        ["-D", "PYTHON=x"],
        ["-D", "SDKCONFIG=x"],
        ["-D", "EXTRA_COMPONENT_DIRS=x"],
        ["-D", "COMPONENTS=main"],
        ["-D", "TOOLCHAIN_FILE=x"],
        ["-D", "PROJECT_VER=1"],
        ["-D", "X=a/b"],
        ["-D", "X=a\\b"],
        ["-D", "X=$(calc)"],
        ["-D", "X=a;b"],
        ["-D", "X=1", "-D", "x=2"],
        ["-D", "SDKCONFIG_DEFAULTS="],
        ["-D", "SDKCONFIG_DEFAULTS=a;;b"],
        ["-D", "SDKCONFIG_DEFAULTS=../a"],
        ["-D", "SDKCONFIG_DEFAULTS=C:/a"],
        ["-D", "SDKCONFIG_DEFAULTS=a", "-D", "sdkconfig_defaults=b"],
        ["-D", "SDKCONFIG_DEFAULTS=" + ";".join(["a"] * 9)],
        ["-D", "X=1"] * 9,
        "-C a",
        ("-C", 1),
    ],
)
def test_grammar_refuses_everything_else_with_one_fixed_code(args):
    with pytest.raises(ValueError, match=f"^{build_options.INVALID}$"):
        build_options.parse(args)


def test_new_reason_codes_are_public():
    for code in (
        build_options.INVALID,
        build_options.NOT_FOUND,
        build_options.UNKNOWN_PRESET,
        "build_options_only_for_registered_build",
    ):
        assert code in PUBLIC_REASON_CODES


# ------------------------------------------------------------------------- select


def _presets():
    return {"cores3": BuildPreset(args=CORES3, description="hw"), "qemu": BuildPreset(args=QEMU)}


def test_select_defaults_to_the_first_preset_and_honours_a_name_or_explicit_args():
    presets = _presets()
    assert build_options.select(presets, None, None) == ("cores3", CORES3)
    assert build_options.select(presets, "qemu", None) == ("qemu", QEMU)
    assert build_options.select(presets, None, ["-C", "x"]) == (None, ["-C", "x"])
    assert build_options.select(presets, None, []) == (None, [])
    assert build_options.select({}, None, None) == (None, [])
    with pytest.raises(ValueError, match=build_options.UNKNOWN_PRESET):
        build_options.select(presets, "nope", None)
    with pytest.raises(ValueError, match=build_options.INVALID):
        build_options.select(presets, "qemu", ["-C", "x"])
    with pytest.raises(ValueError, match=build_options.INVALID):
        build_options.select(presets, None, ["flash"])


# ------------------------------------------------------------------------ resolve


def _checkout(root: Path) -> Path:
    next_dir = root / "firmware" / "next"
    (next_dir / "main").mkdir(parents=True)
    (next_dir / "CMakeLists.txt").write_text("project(next)\n")
    (next_dir / "sdkconfig.defaults").write_text("CONFIG_A=y\n")
    (next_dir / "sdkconfig.defaults.cores3").write_text("CONFIG_B=y\n")
    (next_dir / "sdkconfig.defaults.qemu").write_text("CONFIG_C=y\n")
    (next_dir / "sdkconfig").write_text("# the developer's own QEMU config\n")
    (root / "firmware" / "components" / "core").mkdir(parents=True)
    (root / "firmware" / "components" / "core" / "core.c").write_text("int core;\n")
    return next_dir


def test_resolve_returns_absolute_link_free_paths_inside_the_root(tmp_path):
    next_dir = _checkout(tmp_path)
    source, tokens = build_options.resolve(tmp_path, CORES3 + ["-D", "BOARD=cores3"])
    assert source == next_dir
    assert tokens == [
        "-C",
        str(next_dir),
        "-D",
        "SDKCONFIG_DEFAULTS="
        + (next_dir / "sdkconfig.defaults").as_posix()
        + ";"
        + (next_dir / "sdkconfig.defaults.cores3").as_posix(),
        "-D",
        "BOARD=cores3",
    ]
    # Without -C the defaults are relative to the registered directory itself.
    (tmp_path / "sdkconfig.defaults").write_text("")
    assert build_options.resolve(tmp_path, ["-D", "SDKCONFIG_DEFAULTS=sdkconfig.defaults"]) == (
        tmp_path,
        ["-D", "SDKCONFIG_DEFAULTS=" + (tmp_path / "sdkconfig.defaults").as_posix()],
    )


@pytest.mark.parametrize(
    "args",
    [
        ["-C", "firmware/missing"],
        ["-C", "firmware/next/sdkconfig.defaults"],
        ["-C", "firmware/next", "-D", "SDKCONFIG_DEFAULTS=sdkconfig.defaults.missing"],
        ["-C", "firmware/next", "-D", "SDKCONFIG_DEFAULTS=main"],
    ],
)
def test_resolve_refuses_missing_or_wrongly_typed_paths(tmp_path, args):
    _checkout(tmp_path)
    with pytest.raises(ValueError, match=f"^{build_options.NOT_FOUND}$"):
        build_options.resolve(tmp_path, args)


def test_resolve_refuses_a_linked_directory(tmp_path):
    _checkout(tmp_path)
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (outside / "CMakeLists.txt").write_text("project(x)\n")
    try:
        (tmp_path / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symlink needs a privilege here")
    with pytest.raises(ValueError, match=f"^{build_options.NOT_FOUND}$"):
        build_options.resolve(tmp_path, ["-C", "linked"])


# ------------------------------------------------------------------ registration


def test_presets_are_validated_at_load_and_keep_their_order():
    base = Path("C:/pinbase1") if os.name == "nt" else Path("/pinbase1")
    project = BuildProject(
        project_dir=base / "p",
        trusted_profile=base / "profile.ps1",
        builds={"cores3": {"args": CORES3, "description": "hw"}, "qemu": {"args": QEMU}},
    )
    assert list(project.builds) == ["cores3", "qemu"]
    for builds in (
        {"bad name": {"args": CORES3}},
        {"x": {"args": ["flash", "x"]}},
        {"x": {"args": []}},
        {"x": {"args": CORES3, "extra": 1}},
    ):
        with pytest.raises(ValueError):
            BuildProject(
                project_dir=base / "p", trusted_profile=base / "profile.ps1", builds=builds
            )


def test_digest_is_unchanged_without_presets_and_binds_them_when_present():
    base = Path("C:/pinbase1") if os.name == "nt" else Path("/pinbase1")
    plain = BuildProject(project_dir=base / "p", trusted_profile=base / "profile.ps1")
    with_presets = plain.model_copy(update={"builds": _presets()})
    other = plain.model_copy(update={"builds": {"qemu": BuildPreset(args=QEMU)}})
    assert len({project_digest(plain), project_digest(with_presets), project_digest(other)}) == 3


def test_request_model_takes_options_only_for_registered_builds():
    PrepareRequest(test=TestName.BUILD, job_id="b", project_id="p", build_preset="cores3")
    PrepareRequest(test=TestName.BUILD, job_id="b", project_id="p", build_args=CORES3)
    for fields in (
        {"test": TestName.BUILD, "project_id": "p", "build_preset": "a", "build_args": CORES3},
        {"test": TestName.BUILD, "build_preset": "a"},
        {"test": TestName.SOURCE, "project_id": "p", "source_commit": "a" * 40, "build_args": []},
        {"test": TestName.BUILD, "project_id": "p", "build_preset": "not a name"},
        {"test": TestName.BUILD, "project_id": "p", "build_args": ["x"] * 17},
    ):
        with pytest.raises(ValueError):
            PrepareRequest(job_id="b", **fields)


def test_submit_surface_accepts_options_for_builds_only():
    from esp_device_broker.surface import SUBMIT_RULES, Kind

    for kind, (required, optional) in SUBMIT_RULES.items():
        names = required | optional
        assert ({"build_preset", "build_args"} <= names) == (kind is Kind.BUILD)


# --------------------------------------------------------------- prepare / build


@pytest.fixture
def local(tmp_path):
    if os.name != "nt":
        pytest.skip("the build runs on the external Windows IDF contract")
    harness = Harness(tmp_path)
    checkout = tmp_path / "checkout"
    _checkout(checkout)
    harness.settings.build_projects["stackchan"] = BuildProject(
        project_dir=checkout,
        trusted_profile=harness.profile,
        build_root=tmp_path / "output",
        build_min_free_bytes=0,
        builds=_presets(),
    )
    harness.checkout = checkout
    return harness


def _prepare(harness, job="job", **options):
    return harness.builder.prepare("stackchan", "alice", None, None, **options) | {"job_id": job}


def test_default_preset_is_bound_into_the_plan(local):
    plan = _prepare(local)
    assert plan["build_preset"] == "cores3"
    assert plan["build_args"] == CORES3
    assert plan["argv_template"] == [
        "registered-python",
        "registered-idf.py",
        "-B",
        "fingerprint-build-directory",
        "-D",
        "SDKCONFIG=build-output-sdkconfig",
        *CORES3,
        "build",
    ]
    assert build_options.plan_kwargs(plan) == {"build_preset": "cores3"}
    qemu = _prepare(local, build_preset="qemu")
    explicit = _prepare(local, build_args=CORES3)
    assert "build_preset" not in explicit
    assert build_options.plan_kwargs(explicit) == {"build_args": CORES3}
    # Same options, same inputs: one fingerprint; another preset is another slot.
    assert explicit["fingerprint"] == plan["fingerprint"] != qemu["fingerprint"]


def test_project_without_presets_keeps_the_old_plan_shape(local):
    plain = local.builder.prepare("cardputer", "alice", local.fetch({}), None)
    assert not {"build_args", "build_preset"} & set(plain)
    assert build_options.plan_kwargs(plain) == {}


def test_explicit_empty_options_on_a_preset_project_do_not_fall_back_to_the_default(local):
    with pytest.raises(ValueError, match="idf_project_required"):
        _prepare(local, build_args=[])
    (local.checkout / "CMakeLists.txt").write_text("project(root)\n")
    plan = _prepare(local, build_args=[])
    assert plan["build_args"] == [] and "build_preset" not in plan
    assert "-C" not in plan["argv_template"]
    assert build_options.plan_kwargs(plan) == {"build_args": []}
    assert plan["fingerprint"] != _prepare(local)["fingerprint"]
    PlanApprovals._schema(_schema_plan(plan))


def test_generated_directories_are_not_input_but_sources_outside_the_project_are(local):
    base = _prepare(local)["fingerprint"]
    next_dir = local.checkout / "firmware" / "next"
    (next_dir / "build_cores3").mkdir()
    (next_dir / "build_cores3" / "CMakeCache.txt").write_text("cache\n")
    (next_dir / "build_cores3" / "big.bin").write_bytes(b"x" * 1024)
    (next_dir / "managed_components" / "dep").mkdir(parents=True)
    (next_dir / "managed_components" / "dep" / "dep.c").write_text("int dep;\n")
    (next_dir / "clone" / ".git").mkdir(parents=True)
    (next_dir / "clone" / ".git" / "index").write_bytes(b"index")
    assert _prepare(local)["fingerprint"] == base
    (local.checkout / "firmware" / "components" / "core" / "core.c").write_text("int core2;\n")
    changed = _prepare(local)["fingerprint"]
    assert changed != base
    (next_dir / "sdkconfig.defaults.cores3").write_text("CONFIG_B=n\n")
    assert _prepare(local)["fingerprint"] != changed


def test_prepare_refuses_unknown_presets_and_paths_with_fixed_codes(local):
    with pytest.raises(ValueError, match=build_options.UNKNOWN_PRESET):
        _prepare(local, build_preset="nope")
    with pytest.raises(ValueError, match=build_options.NOT_FOUND):
        _prepare(local, build_args=["-C", "firmware/missing"])
    with pytest.raises(ValueError, match="idf_project_required"):
        _prepare(local, build_args=["-C", "firmware"])


def test_build_runs_idf_with_the_resolved_options_and_a_private_sdkconfig(local):
    plan = _prepare(local)
    local.run(plan)
    args = local.build_args()
    next_dir = local.checkout / "firmware" / "next"
    build_dir = Path(args[args.index("-B") + 1])
    tail = args[args.index("-B") + 2 :]
    assert tail == [
        "-D",
        "SDKCONFIG=" + str(build_dir / "sdkconfig"),
        "-C",
        str(next_dir),
        "-D",
        "SDKCONFIG_DEFAULTS="
        + (next_dir / "sdkconfig.defaults").as_posix()
        + ";"
        + (next_dir / "sdkconfig.defaults.cores3").as_posix(),
        "--no-hints",
        "build",
    ]
    assert (next_dir / "sdkconfig").read_text() == "# the developer's own QEMU config\n"


def test_a_changed_preset_after_prepare_is_a_changed_input(local):
    plan = _prepare(local)
    project = local.settings.build_projects["stackchan"]
    local.settings.build_projects["stackchan"] = project.model_copy(
        update={"builds": {"cores3": BuildPreset(args=QEMU), "qemu": BuildPreset(args=QEMU)}}
    )
    with pytest.raises(ValueError, match="build_inputs_changed"):
        local.run(plan)


# ------------------------------------------------------------------ plan schema


def _schema_plan(details):
    return {
        "version": 1,
        "broker_epoch": "a" * 32,
        "session_id": "b" * 32,
        "device": "mock-cardputer",
        "backend": "mock",
        "job_id": "job",
        "test": TestName.BUILD.value,
        "stages": ["idf_profile", "idf_diagnostics", "idf_build"],
    } | {key: value for key, value in details.items() if key not in ("stages", "job_id")}


def test_plan_schema_accepts_bound_options_and_refuses_edits(local):
    plan = _schema_plan(_prepare(local))
    PlanApprovals._schema(plan)
    for edit in (
        {"build_args": QEMU},
        {"build_args": ["flash", "x"]},
        {"build_args": []},
        {"build_preset": "not a name"},
        {"argv_template": plan["argv_template"][:-1] + ["flash"]},
    ):
        with pytest.raises(ValueError):
            PlanApprovals._schema(plan | edit)
    without = {key: value for key, value in plan.items() if key != "build_args"}
    with pytest.raises(ValueError):
        PlanApprovals._schema(without)
