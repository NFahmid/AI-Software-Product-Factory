"""One reader per ecosystem: manifest files in, ``StackComponent`` out.

Every reader looks only for names from a fixed vocabulary (framework dependencies, lint and test
tools, plugin ids) and for version numbers; nothing it reads from a file is copied into a
component. Commands are templates chosen by the reader, never a script body taken from the
repository. A reader never runs anything.
"""

from __future__ import annotations

import ast
import fnmatch
import os
import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from gtaf_factory.agents.stack.files import (
    DirContext,
    Pins,
    dependency_names,
    first_version,
    json_object,
    mapping,
    read_text,
    toml_table,
    yaml_mapping,
)
from gtaf_factory.policy_engine.credentials import sandbox_always_denied
from gtaf_factory.schemas.stack import MAX_EVIDENCE_PATHS, Language, Role, StackComponent

#: Dependency name -> (framework id, role). The first entry present in a repository wins, so a
#: meta-framework is listed before the library it builds on.
Vocabulary = Sequence[tuple[str, str, Role]]

#: Commands that need an emulator or a platform SDK (Android, Xcode); the sandbox has neither.
_DEVICE_RE = re.compile(
    r"(?i)\b(flutter\s+(build|run|install|attach|drive|emulators|devices)|xcodebuild|"
    r"react-native\s+run-(android|ios)|expo\s+(run|prebuild)|cordova\s+(run|build|emulate)|"
    r"(gradlew?|\./gradlew)\s+(\S+\s+)*assemble|adb\s)"
)

_NODE_VOCABULARY: Vocabulary = (
    ("react-native", "react-native", "frontend"),
    ("expo", "expo", "frontend"),
    ("@capacitor/core", "capacitor", "frontend"),
    ("next", "next", "frontend"),
    ("nuxt", "nuxt", "frontend"),
    ("@remix-run/react", "remix", "frontend"),
    ("astro", "astro", "frontend"),
    ("gatsby", "gatsby", "frontend"),
    ("@sveltejs/kit", "sveltekit", "frontend"),
    ("@angular/core", "angular", "frontend"),
    ("vue", "vue", "frontend"),
    ("svelte", "svelte", "frontend"),
    ("solid-js", "solid", "frontend"),
    ("react", "react", "frontend"),
    ("@nestjs/core", "nestjs", "backend"),
    ("fastify", "fastify", "backend"),
    ("express", "express", "backend"),
    ("koa", "koa", "backend"),
    ("hono", "hono", "backend"),
    ("@hapi/hapi", "hapi", "backend"),
)
_NODE_MOBILE = {"react-native", "expo", "capacitor"}
_NODE_LOCKFILES = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("package-lock.json", "npm"),
    ("npm-shrinkwrap.json", "npm"),
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
)
_NODE_MANAGERS = ("npm", "pnpm", "yarn", "bun")
_PACKAGE_MANAGER_RE = re.compile(r"^(npm|pnpm|yarn|bun)@(\d+(?:\.\d+){0,2})")

_PYTHON_VOCABULARY: Vocabulary = (
    ("fastapi", "fastapi", "backend"),
    ("django", "django", "backend"),
    ("flask", "flask", "backend"),
    ("litestar", "litestar", "backend"),
    ("starlette", "starlette", "backend"),
    ("sanic", "sanic", "backend"),
    ("tornado", "tornado", "backend"),
    ("aiohttp", "aiohttp", "backend"),
    ("pyramid", "pyramid", "backend"),
    ("bottle", "bottle", "backend"),
)
_PYTHON_LOCKFILES = (
    ("poetry.lock", "poetry"),
    ("uv.lock", "uv"),
    ("pdm.lock", "pdm"),
    ("Pipfile.lock", "pipenv"),
)
_PYTHON_LINTERS = (("ruff", "ruff check ."), ("flake8", "flake8"), ("pylint", "pylint"))
_REQUIREMENT_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")

_GO_VOCABULARY = (
    ("github.com/gin-gonic/gin", "gin"),
    ("github.com/labstack/echo", "echo"),
    ("github.com/gofiber/fiber", "fiber"),
    ("github.com/go-chi/chi", "chi"),
    ("github.com/gorilla/mux", "gorilla-mux"),
    ("github.com/beego/beego", "beego"),
)
_GO_MODULE_RE = re.compile(r"^\s*(?:require\s+)?([A-Za-z0-9._~/-]+)\s+v\d", re.MULTILINE)
_GO_DIRECTIVE_RE = re.compile(r"^\s*go\s+(\d+(?:\.\d+){0,2})\b", re.MULTILINE)

_RUST_VOCABULARY: Vocabulary = (
    ("axum", "axum", "backend"),
    ("actix-web", "actix-web", "backend"),
    ("rocket", "rocket", "backend"),
    ("warp", "warp", "backend"),
    ("poem", "poem", "backend"),
    ("leptos", "leptos", "frontend"),
    ("yew", "yew", "frontend"),
    ("dioxus", "dioxus", "frontend"),
    ("sycamore", "sycamore", "frontend"),
)
_RUST_CHANNEL_RE = re.compile(r"^(stable|beta|nightly(-\d{4}-\d{2}-\d{2})?|\d+\.\d+(\.\d+)?)$")

_JVM_VOCABULARY: Vocabulary = (
    ("com.android.", "android", "frontend"),
    ("spring-boot", "spring-boot", "backend"),
    ("quarkus", "quarkus", "backend"),
    ("micronaut", "micronaut", "backend"),
    ("ktor", "ktor", "backend"),
)
_GRADLE_LINTERS = (
    ("spotless", "spotlessCheck"),
    ("ktlint", "ktlintCheck"),
    ("detekt", "detekt"),
    ("checkstyle", "checkstyleMain"),
)
_GRADLE_JAVA_RES = (
    re.compile(r"JavaLanguageVersion\.of\(\s*(\d+)"),
    re.compile(r"jvmToolchain\(\s*(\d+)"),
    re.compile(r"JavaVersion\.VERSION_(\d+)(?:_(\d+))?"),
    re.compile(r"(?:source|target)Compatibility\s*=?\s*['\"]?(\d+(?:\.\d+)?)"),
)
_MAVEN_JAVA_RE = re.compile(
    r"<(?:java\.version|maven\.compiler\.(?:release|source|target))>\s*(\d+(?:\.\d+)?)\s*<"
)
_GRADLE_WRAPPER_RE = re.compile(r"gradle-(\d+(?:\.\d+){0,2})-")
_ANDROID_COMPILE_SDK_RE = re.compile(
    r"compileSdk(?:Version)?\s*(?:=|\()?\s*(?:android-)?['\"]?(\d{2})\b"
)
_CATALOG_SDK_RE = re.compile(r"(?im)^\s*(?:android-)?compile-?sdk\s*=\s*['\"](\d{2})['\"]")
_ANDROID_BUILD_TOOLS_RE = re.compile(r"buildToolsVersion\s*(?:=|\()?\s*['\"](\d{2}\.\d\.\d)['\"]")

_DOTNET_FRAMEWORK_RE = re.compile(r"<TargetFrameworks?>\s*net(?:coreapp)?(\d+(?:\.\d+)?)")

_RUBY_VOCABULARY: Vocabulary = (
    ("rails", "rails", "backend"),
    ("sinatra", "sinatra", "backend"),
    ("hanami", "hanami", "backend"),
    ("rack", "rack", "backend"),
)
_GEM_RE = re.compile(r"""^\s*gem\s+['"]([A-Za-z0-9_.-]+)['"]""", re.MULTILINE)
_RUBY_VERSION_RE = re.compile(r"""^\s*ruby\s+['"](\d+(?:\.\d+){0,2})['"]""", re.MULTILINE)

_PHP_VOCABULARY: Vocabulary = (
    ("laravel/framework", "laravel", "backend"),
    ("symfony/framework-bundle", "symfony", "backend"),
    ("slim/slim", "slim", "backend"),
    ("cakephp/cakephp", "cakephp", "backend"),
    ("yiisoft/yii2", "yii", "backend"),
)

_ELIXIR_VOCABULARY: Vocabulary = (
    (":phoenix,", "phoenix", "backend"),
    (":plug_cowboy,", "plug", "backend"),
    (":bandit,", "plug", "backend"),
)
_MIX_DEP_RE = re.compile(r"\{\s*:([a-z_][a-z0-9_]*)\s*,")
_MIX_ELIXIR_RE = re.compile(r"""\belixir:\s*["'][^"']*?(\d+\.\d+)""")

_DART_BACKEND = {"shelf": "shelf", "dart_frog": "dart-frog", "serverpod": "serverpod"}
_FVM_CHANNELS = {"stable", "beta", "dev", "master"}

_NPM_REGISTRY = ["registry.npmjs.org"]
_PYTHON_REGISTRIES = ["files.pythonhosted.org", "pypi.org"]
_GRADLE_ANDROID_REGISTRIES = ["dl.google.com", "maven.google.com"]


# ----- helpers --------------------------------------------------------------------------------


def _build(
    ctx: DirContext,
    pins: Pins,
    *,
    toolchain: str,
    language: Language,
    package_manager: str,
    role: Role = "unknown",
    framework: str | None = None,
    lockfile: str | None = None,
    install: str | None = None,
    lint: str | None = None,
    test: str | None = None,
    registries: Iterable[str] = (),
    needs_device_sdk: bool = False,
    evidence: Iterable[str] = (),
) -> StackComponent:
    paths = {*evidence, *pins.sources.values()}
    if lockfile:
        paths.add(lockfile)
    return StackComponent(
        path=ctx.rel,
        role=role,
        language=language,
        framework=framework,
        toolchain=toolchain,
        version_pins=dict(pins.versions),
        version_pin_sources=dict(pins.sources),
        package_manager=package_manager,
        lockfile=lockfile,
        install_command=install,
        lint_command=lint,
        test_command=test,
        registries=sorted(set(registries)),
        needs_device_sdk=needs_device_sdk,
        evidence_paths=sorted(paths)[:MAX_EVIDENCE_PATHS],
    )


def _classify(names: set[str], vocabulary: Vocabulary) -> tuple[str | None, Role]:
    for name, framework, role in vocabulary:
        if name in names:
            return framework, role
    return None, "unknown"


def _directory_of(path: str) -> str:
    return path.rpartition("/")[0] or "."


def _text_has(text: str, vocabulary: Vocabulary) -> tuple[str | None, Role]:
    lowered = text.lower()
    for token, framework, role in vocabulary:
        if token in lowered:
            return framework, role
    return None, "unknown"


def _scripts_need_device(scripts: object) -> bool:
    return any(
        isinstance(body, str) and _DEVICE_RE.search(body) for body in mapping(scripts).values()
    )


def _has_files(directory: os.PathLike[str] | str, suffix: str, limit: int = 2000) -> bool:
    """Whether a file ending in ``suffix`` is under ``directory`` (bounded, links not followed)."""
    seen = 0
    for _root, _dirs, names in os.walk(directory):
        for name in names:
            seen += 1
            if name.endswith(suffix):
                return True
            if seen > limit:
                return False
    return False


# ----- Node -----------------------------------------------------------------------------------


def _workspace_globs(ctx: DirContext, directory: os.PathLike[str] | str) -> list[str]:
    """The member globs a folder's package.json (``workspaces``) or pnpm-workspace.yaml declares."""
    folder = Path(directory)
    globs: list[str] = []
    data = json_object(read_text(folder / "package.json"))
    workspaces = (data or {}).get("workspaces")
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    if isinstance(workspaces, list):
        globs += [w for w in workspaces if isinstance(w, str)]
    pnpm = yaml_mapping(read_text(folder / "pnpm-workspace.yaml"))
    packages = (pnpm or {}).get("packages")
    if isinstance(packages, list):
        globs += [p for p in packages if isinstance(p, str) and not p.startswith("!")]
    return globs[:200]


def node_workspace_root(ctx: DirContext) -> str | None:
    """The folder of the npm / pnpm / yarn workspace this folder is a member of, or None."""
    for directory, rel in list(ctx._ancestors())[1:]:
        for pattern in _workspace_globs(ctx, directory):
            member = ctx.rel if rel == "." else ctx.rel.removeprefix(rel + "/")
            cleaned = pattern.strip().removeprefix("./").rstrip("/")
            if cleaned and (
                fnmatch.fnmatchcase(member, cleaned)
                or (cleaned.endswith("/**") and member.startswith(cleaned[:-3]))
            ):
                return rel
    return None


def _exec(manager: str) -> str:
    """How a package's own binary is run with ``manager`` (``npx tsc``, ``pnpm exec tsc``)."""
    return {"npm": "npx", "pnpm": "pnpm exec", "yarn": "yarn", "bun": "bunx"}.get(manager, "npx")


#: Names in a ``.env.example`` (and its kin) that a test run needs set. Only the names are read.
_ENV_EXAMPLES = (".env.example", ".env.sample", ".env.template", ".env.dist", "env.example")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]{0,63})\s*=", re.MULTILINE)


def placeholder_value(name: str) -> str:
    """A harmless value for an environment variable a project's tests read, chosen from its name
    alone (the repository's own example values are never copied: they may be real secrets)."""
    upper = name.upper()
    if upper in {"DEBUG", "TESTING"} or upper.endswith(("_DEBUG", "_ENABLED")):
        return "true"
    if "DATABASE_URL" in upper or upper.endswith(("_DB_URL", "_DSN")):
        return "sqlite:///factory-test.sqlite3"
    if "REDIS" in upper or "BROKER" in upper or "CELERY" in upper:
        return "redis://localhost:6379/0"
    if upper.endswith(("_URL", "_URI", "_ENDPOINT", "_HOST_URL")):
        return "http://localhost"
    if upper.endswith(("_HOST", "_HOSTNAME")):
        return "localhost"
    if upper == "ALLOWED_HOSTS" or upper.endswith("_ALLOWED_HOSTS"):
        return "localhost,127.0.0.1,testserver"
    if upper.endswith("_PORT") or upper == "PORT":
        return "8000"
    if upper.endswith("EMAIL") or upper.endswith("_FROM"):
        return "test@example.com"
    if upper.endswith(("_ENV", "ENVIRONMENT")) or upper in {"NODE_ENV", "APP_ENV"}:
        return "test"
    if upper.endswith(("_TIMEOUT", "_SECONDS", "_TTL", "_MINUTES", "_DAYS", "_SIZE", "_LIMIT")):
        return "60"
    return "factory-test-placeholder"


def env_placeholders(ctx: DirContext, extra_names: Iterable[str] = ()) -> dict[str, str]:
    """Placeholders for the variables the folder's (or the repository's) example env file names."""
    names: list[str] = []
    for filename in _ENV_EXAMPLES:
        found = ctx.find_up(filename)
        if found is not None:
            names += _ENV_LINE_RE.findall(found[1])
    names += list(extra_names)
    out: dict[str, str] = {}
    for name in names:
        # A name the sandbox always refuses (DATABASE_*, DB_*, PG*, ...) would get the whole check
        # rejected before it runs, so it is left out: the tests then run with their own defaults.
        if (
            name not in out
            and len(out) < 30
            and name not in _NEVER_SET
            and not sandbox_always_denied(name)
        ):
            out[name] = placeholder_value(name)
    return out


#: Variables a test environment must never set: the sandbox's own (and those that change how
#: programs are loaded).
_NEVER_SET = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "TMPDIR",
        "LANG",
        "CI",
        "PYTHONUSERBASE",
        "PYTHONPATH",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "JAVA_TOOL_OPTIONS",
    }
)


def detect_node(ctx: DirContext) -> list[StackComponent]:
    data = json_object(ctx.read("package.json"))
    if data is None:
        ctx.scan.warn(f"unreadable manifest: {ctx.path_of('package.json')}")
        data = {}
    names = dependency_names(
        data.get("dependencies"), data.get("devDependencies"), data.get("peerDependencies")
    )
    scripts = mapping(data.get("scripts"))
    framework, role = _classify(names, _NODE_VOCABULARY)
    if framework is None and any(k in data for k in ("main", "module", "exports", "types")):
        if data.get("private") is not True:
            role = "library"
    language: Language = (
        "typescript" if "typescript" in names or ctx.has("tsconfig.json") else "javascript"
    )

    manager_field = data.get("packageManager")
    declared = _PACKAGE_MANAGER_RE.match(manager_field) if isinstance(manager_field, str) else None
    lockfile = ctx.find_up_file(*(name for name, _ in _NODE_LOCKFILES))
    manager = dict(_NODE_LOCKFILES).get(lockfile.rpartition("/")[2]) if lockfile else None
    manager = manager or (declared.group(1) if declared else "npm")
    if manager not in _NODE_MANAGERS:
        manager = "npm"
    root = node_workspace_root(ctx)
    # A workspace member's packages are installed by the workspace's root: installing in the
    # member alone would ignore the shared lock file (and fail with pnpm or yarn).
    install_dir = root if root is not None else ctx.rel
    frozen = lockfile is not None and _directory_of(lockfile) == install_dir

    pins = Pins()
    ctx.pin_file(pins, "node", ".nvmrc")
    ctx.pin_file(pins, "node", ".node-version")
    ctx.pin_tool_versions(pins, "node", "nodejs", "node")
    manifest_path = ctx.path_of("package.json")
    pins.add("node", first_version(mapping(data.get("volta")).get("node")), manifest_path)
    pins.add("node", first_version(mapping(data.get("engines")).get("node")), manifest_path)
    if declared and declared.group(1) == manager:
        pins.add(manager, declared.group(2), manifest_path)
    if manager == "yarn" and not declared:
        # yarn 2+ (berry) keeps `.yarnrc.yml` and a lock file with a `__metadata` header; with no
        # `packageManager` to say which release, a current 4.x is what the image prepares.
        found_lock = ctx.find_up("yarn.lock")
        lock_text = found_lock[1] if found_lock else None
        berry_file = ctx.find_up_file(".yarnrc.yml")
        if berry_file or (lock_text and "__metadata:" in lock_text):
            pins.add("yarn", "4.9.2", berry_file or lockfile or manifest_path)

    # --ignore-scripts (red-team G3): installing never runs a package's lifecycle scripts.
    install = {
        "npm": "npm ci --ignore-scripts" if frozen else "npm install --ignore-scripts",
        "pnpm": (
            "pnpm install --frozen-lockfile --ignore-scripts"
            if frozen
            else "pnpm install --ignore-scripts"
        ),
        "yarn": (
            "yarn install --frozen-lockfile --ignore-scripts"
            if frozen
            else "yarn install --ignore-scripts"
        ),
        "bun": "bun install --ignore-scripts",
    }[manager]
    run = "bun run" if manager == "bun" else f"{manager} run"
    test_body = scripts.get("test")
    has_test = isinstance(test_body, str) and "no test specified" not in test_body
    typecheck_script = next((s for s in ("typecheck", "type-check", "tsc") if s in scripts), None)
    if typecheck_script is not None:
        typecheck: str | None = f"{run} {typecheck_script}"
    elif language == "typescript" and ctx.has("tsconfig.json") and "typescript" in names:
        typecheck = f"{_exec(manager)} tsc --noEmit"
    else:
        typecheck = None
    prepare: list[str] = []
    if ("prisma" in names or "@prisma/client" in names) and (
        (ctx.directory / "prisma" / "schema.prisma").is_file() or ctx.has("schema.prisma")
    ):
        prepare.append(f"{_exec(manager)} prisma generate")
    env: dict[str, str] = {}
    if framework == "next":
        env["NEXT_TELEMETRY_DISABLED"] = "1"
    env.update(env_placeholders(ctx))
    component = _build(
        ctx,
        pins,
        # Every Node project, whatever its package manager, runs in the image that carries npm,
        # pnpm, yarn and bun (sandbox/toolchains/node-npm.yaml).
        toolchain="node-npm",
        language=language,
        package_manager=manager,
        role=role,
        framework=framework,
        lockfile=lockfile,
        install=install if root is None else None,
        lint=f"{run} lint" if "lint" in scripts else None,
        test=(f"{manager} test" if manager != "bun" else "bun run test") if has_test else None,
        registries=_NPM_REGISTRY + (["registry.yarnpkg.com"] if manager == "yarn" else []),
        needs_device_sdk=framework in _NODE_MOBILE or _scripts_need_device(scripts),
        evidence=[manifest_path]
        + ([ctx.path_of("tsconfig.json")] if ctx.has("tsconfig.json") else []),
    )
    return [
        component.model_copy(
            update={
                "install_root": root,
                "typecheck_command": typecheck,
                "prepare_commands": prepare,
                "env": env,
            }
        )
    ]


# ----- Python ---------------------------------------------------------------------------------


def _requirement_names(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = _REQUIREMENT_NAME_RE.match(line)
        if match:
            names.add(match.group(1).lower().replace("_", "-"))
    return names


def _pep508_names(values: object) -> set[str]:
    if not isinstance(values, list):
        return set()
    return {
        match.group(1).lower().replace("_", "-")
        for value in values
        if isinstance(value, str) and (match := _REQUIREMENT_NAME_RE.match(value.strip()))
    }


_REQUIREMENTS_RE = re.compile(r"requirements[\w.-]*\.(txt|in)")
#: Requirement files named for a purpose: what a test run needs first, production last.
_DEV_WORDS = ("dev", "test", "local", "ci", "lint", "check")
_PROD_WORDS = ("prod", "production", "deploy", "docker", "heroku")
_DJANGO_SETTINGS_RE = re.compile(
    r"""DJANGO_SETTINGS_MODULE['"]\s*,\s*['"]([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,6})['"]"""
)
_PYTEST_DJANGO_SETTINGS_RE = re.compile(
    r"""^\s*DJANGO_SETTINGS_MODULE\s*=\s*['"]?([A-Za-z_][A-Za-z0-9_.]{0,120})""", re.MULTILINE
)
#: ``os.environ["NAME"]`` / ``os.getenv("NAME")`` with no default / ``env("NAME")``: a variable the
#: code reads and fails without.
_PY_ENV_RE = re.compile(
    r"""(?:os\.environ\[\s*['"]([A-Z][A-Z0-9_]{1,63})['"]\s*\]"""
    r"""|\benv(?:\.str|\.bool|\.int|\.list|\.db|\.url)?\(\s*['"]([A-Z][A-Z0-9_]{1,63})['"]\s*\))"""
)
#: ``config("NAME")`` (python-decouple) with no default: a variable the code reads and fails without.
_DECOUPLE_RE = re.compile(r"""(?<![\w.])config\(\s*['"]([A-Z][A-Z0-9_]{1,63})['"]\s*\)""")
MAX_ENV_SCAN_FILES = 200
#: Requirements that are compiled from source on install (the ``-binary`` wheels are different
#: names): the image then needs a compiler and client libraries.
_NATIVE_PYTHON_PACKAGES = frozenset(
    {
        "psycopg2",
        "mysqlclient",
        "python-ldap",
        "pyodbc",
        "uwsgi",
        "pycairo",
        "pygraphviz",
        "pycurl",
        "xmlsec",
        "dlib",
        "mysql-python",
        "cx-oracle",
    }
)
#: Requirements that mean the project talks to a database or cache server.
_PYTHON_SERVICE_PACKAGES: dict[str, str] = {
    "psycopg2": "postgres",
    "psycopg2-binary": "postgres",
    "psycopg": "postgres",
    "asyncpg": "postgres",
    "mysqlclient": "mysql",
    "pymysql": "mysql",
    "aiomysql": "mysql",
    "mysql-connector-python": "mysql",
    "redis": "redis",
    "django-redis": "redis",
    "aioredis": "redis",
}
_DB_URL_SCHEMES: dict[str, str] = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "redis": "redis",
}
_DB_URL_RE = re.compile(
    r"^\s*[A-Z_]*(?:DATABASE|DB|REDIS|CACHE|BROKER)[A-Z_]*\s*=\s*['\"]?([a-z+]+)://", re.MULTILINE
)


def _requirement_files(ctx: DirContext) -> list[str]:
    """Requirement files of the project in ``ctx`` (relative to its folder), the ones a test run
    needs in install order: the base file first, then dev and test ones; production-only and
    ``.in`` files (pip-tools sources of a compiled ``.txt``) last or not at all."""
    found = [n for n in ctx.files if _REQUIREMENTS_RE.fullmatch(n)]
    for folder in ("requirements", "reqs", "requirement"):
        if folder in ctx.dirs:
            try:
                names = sorted(os.listdir(ctx.directory / folder))
            except OSError:
                names = []
            found += [
                f"{folder}/{n}"
                for n in names
                if n.endswith((".txt", ".in")) and (ctx.directory / folder / n).is_file()
            ]
    txt = {f for f in found if f.endswith(".txt")}
    # A pip-tools source (``.in``) is used only when there is no compiled file next to it.
    found = [f for f in found if f.endswith(".txt") or f[:-3] + ".txt" not in txt]

    def rank(name: str) -> tuple[int, str]:
        stem = name.rsplit("/", 1)[-1].lower()
        if any(word in stem for word in _PROD_WORDS):
            return 3, name
        if any(word in stem for word in _DEV_WORDS):
            return 1, name
        return 0, name

    ranked = sorted(found, key=rank)
    usable = [f for f in ranked if rank(f)[0] < 3]
    return (usable or ranked)[:6]


def _settings_class_names(text: str) -> list[str]:
    """Environment variables a pydantic ``BaseSettings`` class reads and has no default for."""
    if "BaseSettings" not in text:
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not any(
            (isinstance(b, ast.Name) and b.id == "BaseSettings")
            or (isinstance(b, ast.Attribute) and b.attr == "BaseSettings")
            for b in node.bases
        ):
            continue
        prefix = ""
        for stmt in ast.walk(node):
            if (
                isinstance(stmt, ast.keyword)
                and stmt.arg == "env_prefix"
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                prefix = stmt.value.value
            elif (
                isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "env_prefix" for t in stmt.targets)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                prefix = stmt.value.value
        for stmt in node.body:
            if (
                isinstance(stmt, ast.AnnAssign)
                and stmt.value is None
                and isinstance(stmt.target, ast.Name)
                and not stmt.target.id.startswith("_")
            ):
                name = (prefix + stmt.target.id).upper()
                if re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", name):
                    names.append(name)
    return names


def _python_env_names(ctx: DirContext) -> list[str]:
    """Variables the project's own code reads with no default (bounded scan, names only)."""
    names: list[str] = []
    seen = 0
    for base, dirs, files in os.walk(ctx.directory):
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and d.lower() not in {"node_modules", "venv", "tests", "test", "migrations", "build"}
        ]
        for name in files:
            if not name.endswith(".py") or name.startswith("test_"):
                continue
            seen += 1
            if seen > MAX_ENV_SCAN_FILES:
                return names
            text = read_text(Path(base) / name)
            found = [m.group(1) or m.group(2) for m in _PY_ENV_RE.finditer(text or "")]
            found += _DECOUPLE_RE.findall(text or "")
            found += _settings_class_names(text or "")
            for value in found:
                if value not in names:
                    names.append(value)
    return names[:20]


def _env_example_services(ctx: DirContext) -> set[str]:
    """Services named by the scheme of a URL variable in the project's example env file."""
    found: set[str] = set()
    for filename in _ENV_EXAMPLES:
        located = ctx.find_up(filename)
        if located is None:
            continue
        for scheme in _DB_URL_RE.findall(located[1]):
            service = _DB_URL_SCHEMES.get(scheme.split("+")[0])
            if service:
                found.add(service)
    return found


def _django_settings(ctx: DirContext) -> str | None:
    """The settings module a Django project runs with (``manage.py``, pytest's configuration)."""
    for name in ("pytest.ini", "setup.cfg", "pyproject.toml", "tox.ini"):
        match = _PYTEST_DJANGO_SETTINGS_RE.search(ctx.read(name) or "")
        if match and re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,6}", match.group(1)
        ):
            return match.group(1)
    match = _DJANGO_SETTINGS_RE.search(ctx.read("manage.py") or "")
    return match.group(1) if match else None


def detect_python(ctx: DirContext) -> list[StackComponent]:
    pyproject_text = ctx.read("pyproject.toml")
    pyproject = toml_table(pyproject_text)
    if pyproject_text is not None and pyproject is None:
        ctx.scan.warn(f"unreadable manifest: {ctx.path_of('pyproject.toml')}")
    requirements = _requirement_files(ctx)
    sibling = bool(requirements) or ctx.has("setup.py") or ctx.has("Pipfile")
    project = mapping((pyproject or {}).get("project"))
    tool = mapping((pyproject or {}).get("tool"))
    poetry = mapping(tool.get("poetry"))
    declares_package = bool(
        project or poetry or "build-system" in (pyproject or {}) or "uv" in tool or "pdm" in tool
    )
    if pyproject is not None and not declares_package and not sibling:
        return []  # a pyproject.toml that only configures tools is not a Python project

    names: set[str] = set()
    evidence: list[str] = []
    if pyproject_text is not None:
        evidence.append(ctx.path_of("pyproject.toml"))
        names |= _pep508_names(project.get("dependencies"))
        for group in mapping(project.get("optional-dependencies")).values():
            names |= _pep508_names(group)
        for group in mapping((pyproject or {}).get("dependency-groups")).values():
            names |= _pep508_names(group)
        names |= dependency_names(poetry.get("dependencies"), mapping(poetry.get("group")))
        for group in mapping(poetry.get("group")).values():
            names |= dependency_names(mapping(group).get("dependencies"))
    for name in requirements:
        names |= _requirement_names(read_text(ctx.directory / name) or "")
        evidence.append(ctx.path_of(name))
    for fixed in ("setup.py", "Pipfile"):
        text = ctx.read(fixed)
        if text is not None:
            evidence.append(ctx.path_of(fixed))
            # Only a fixed vocabulary is looked for; the file is never imported or run.
            lowered = text.lower()
            names |= {
                word
                for word in (
                    *(v[0] for v in _PYTHON_VOCABULARY),
                    "pytest",
                    "ruff",
                    "flake8",
                    "pylint",
                )
                if re.search(rf"(?<![\w-]){word}(?![\w-])", lowered)
            }
    names = {n.replace("_", "-") for n in names}
    framework, role = _classify(names, _PYTHON_VOCABULARY)
    if (
        framework is None
        and project
        and "scripts" not in project
        and "build-system" in (pyproject or {})
    ):
        role = "library"

    lockfile = ctx.find_up_file(*(name for name, _ in _PYTHON_LOCKFILES))
    lock_manager = dict(_PYTHON_LOCKFILES).get(lockfile.rpartition("/")[2]) if lockfile else None
    if lock_manager:
        manager = lock_manager
    elif poetry:
        manager = "poetry"
    elif "uv" in tool:
        manager = "uv"
    elif "pdm" in tool:
        manager = "pdm"
    elif ctx.has("Pipfile"):
        manager = "pipenv"
    else:
        manager = "pip"
    if lockfile and _directory_of(lockfile) != ctx.rel:
        lockfile = None

    install = {
        "poetry": "poetry install",
        "uv": "uv sync",
        "pdm": "pdm install",
        "pipenv": "pipenv install --dev",
    }.get(manager)
    if install is None:
        if requirements:
            install = f"pip install -r {requirements[0]}"
        elif project or poetry or ctx.has("setup.py"):
            install = "pip install -e ."
    pytest_declared = (
        "pytest" in tool
        or "pytest" in names
        or ctx.has("pytest.ini")
        or ctx.has("conftest.py")
        or "pytest-django" in names
    )
    # Every manager's packages end up in the sandbox's one user site (the install step exports
    # them for pip), so the checks run the tools directly, without ``poetry run``.
    lint = None
    for name, command in _PYTHON_LINTERS:
        if name in tool or name in names or (name == "ruff" and ctx.has("ruff.toml")):
            lint = command
            break
    has_tests = any(d in ctx.dirs for d in ("tests", "test"))
    test: str | None = (
        "pytest" if pytest_declared or (has_tests and framework != "django") else None
    )
    env: dict[str, str] = {}
    if framework == "django":
        settings_module = _django_settings(ctx)
        if settings_module:
            env["DJANGO_SETTINGS_MODULE"] = settings_module
        if test is None and ctx.has("manage.py"):
            test = "python manage.py test"
    env.update(env_placeholders(ctx, _python_env_names(ctx)))
    typecheck: str | None = None
    if framework == "django" and ctx.has("manage.py"):
        typecheck = "python manage.py check"
    services = sorted(
        {_PYTHON_SERVICE_PACKAGES[n] for n in names if n in _PYTHON_SERVICE_PACKAGES}
        | _env_example_services(ctx)
    )

    pins = Pins()
    ctx.pin_file(pins, "python", ".python-version")
    ctx.pin_tool_versions(pins, "python", "python")
    manifest = ctx.path_of("pyproject.toml")
    pins.add("python", first_version(project.get("requires-python")), manifest)
    pins.add("python", first_version(mapping(poetry.get("dependencies")).get("python")), manifest)
    component = _build(
        ctx,
        pins,
        toolchain="python",
        language="python",
        package_manager=manager,
        role=role,
        framework=framework,
        lockfile=lockfile,
        install=install,
        lint=lint,
        test=test,
        registries=_PYTHON_REGISTRIES,
        evidence=evidence,
    )
    return [
        component.model_copy(
            update={
                "install_files": [ctx.path_of(name) for name in requirements],
                "env": env,
                "typecheck_command": typecheck,
                "native_build": bool(names & _NATIVE_PYTHON_PACKAGES),
                "services": services,
            }
        )
    ]


# ----- Go -------------------------------------------------------------------------------------


def detect_go(ctx: DirContext) -> list[StackComponent]:
    text = ctx.read("go.mod") or ""
    modules = _GO_MODULE_RE.findall(text)
    framework = next(
        (name for prefix, name in _GO_VOCABULARY if any(m.startswith(prefix) for m in modules)),
        None,
    )
    pins = Pins()
    directive = _GO_DIRECTIVE_RE.search(text)
    pins.add("go", directive.group(1) if directive else None, ctx.path_of("go.mod"))
    ctx.pin_tool_versions(pins, "go", "golang", "go")
    return [
        _build(
            ctx,
            pins,
            toolchain="go",
            language="go",
            package_manager="go",
            role="backend" if framework else "unknown",
            framework=framework,
            lockfile=ctx.path_of("go.sum") if ctx.has("go.sum") else None,
            install="go mod download",
            lint="go vet ./...",
            test="go test ./...",
            registries=["proxy.golang.org", "sum.golang.org"],
            evidence=[ctx.path_of("go.mod")],
        )
    ]


# ----- Rust -----------------------------------------------------------------------------------


def _rust_channel(value: object) -> str | None:
    return value if isinstance(value, str) and _RUST_CHANNEL_RE.match(value.strip()) else None


def detect_rust(ctx: DirContext) -> list[StackComponent]:
    cargo = toml_table(ctx.read("Cargo.toml"))
    if cargo is None:
        ctx.scan.warn(f"unreadable manifest: {ctx.path_of('Cargo.toml')}")
        cargo = {}
    workspace = mapping(cargo.get("workspace"))
    if workspace:
        ctx.scan.aggregators.add(("rust", ctx.rel))
    names = dependency_names(
        cargo.get("dependencies"),
        cargo.get("dev-dependencies"),
        workspace.get("dependencies"),
        *(mapping(t).get("dependencies") for t in mapping(cargo.get("target")).values()),
    )
    framework, role = _classify(names, _RUST_VOCABULARY)
    if framework is None and (ctx.directory / "src" / "lib.rs").is_file():
        if not (ctx.directory / "src" / "main.rs").is_file() and "bin" not in cargo:
            role = "library"

    pins = Pins()
    toolchain_toml = ctx.find_up("rust-toolchain.toml")
    if toolchain_toml is not None:
        channel = mapping(toml_table(toolchain_toml[1])).get("toolchain")
        pins.add("rust", _rust_channel(mapping(channel).get("channel")), toolchain_toml[0])
    legacy = ctx.find_up("rust-toolchain")
    if legacy is not None:
        first_line = legacy[1].strip().splitlines()[0] if legacy[1].strip() else ""
        pins.add("rust", _rust_channel(first_line), legacy[0])
    ctx.pin_tool_versions(pins, "rust", "rust")
    pins.add(
        "rust",
        first_version(mapping(cargo.get("package")).get("rust-version")),
        ctx.path_of("Cargo.toml"),
    )

    lockfile = ctx.find_up_file("Cargo.lock")
    return [
        _build(
            ctx,
            pins,
            toolchain="rust",
            language="rust",
            package_manager="cargo",
            role=role,
            framework=framework,
            lockfile=lockfile,
            install="cargo fetch",
            lint="cargo clippy --all-targets",
            test="cargo test",
            registries=["crates.io", "index.crates.io", "static.crates.io"],
            evidence=[ctx.path_of("Cargo.toml")],
        )
    ]


# ----- Java and Kotlin (Maven, Gradle) --------------------------------------------------------


def detect_maven(ctx: DirContext) -> list[StackComponent]:
    text = ctx.read("pom.xml") or ""
    if "<modules>" in text:
        ctx.scan.aggregators.add(("java-maven", ctx.rel))
    lowered = text.lower()
    framework, role = _text_has(lowered, _JVM_VOCABULARY[1:])
    wrapper = ctx.find_up_file("mvnw")
    mvn = "./mvnw" if wrapper else "mvn"
    pins = Pins()
    ctx.pin_file(pins, "java", ".java-version")
    ctx.pin_tool_versions(pins, "java", "java")
    match = _MAVEN_JAVA_RE.search(text)
    pins.add("java", match.group(1) if match else None, ctx.path_of("pom.xml"))
    language: Language = (
        "kotlin" if "kotlin-maven-plugin" in lowered or "kotlin-stdlib" in lowered else "java"
    )
    return [
        _build(
            ctx,
            pins,
            toolchain="java-maven",
            language=language,
            package_manager="maven",
            role=role,
            framework=framework,
            install=f"{mvn} -B dependency:resolve",
            lint=f"{mvn} -B checkstyle:check" if "maven-checkstyle-plugin" in lowered else None,
            test=f"{mvn} -B test",
            registries=["repo.maven.apache.org"],
            evidence=[ctx.path_of("pom.xml")] + ([wrapper] if wrapper else []),
        )
    ]


def detect_gradle(ctx: DirContext) -> list[StackComponent]:
    build_names = [n for n in ("build.gradle", "build.gradle.kts") if ctx.has(n)]
    settings_names = [n for n in ("settings.gradle", "settings.gradle.kts") if ctx.has(n)]
    texts = [ctx.read(n) or "" for n in (*build_names, *settings_names)]
    text = "\n".join(texts)
    if any(re.search(r"\binclude\b", ctx.read(n) or "") for n in settings_names):
        ctx.scan.aggregators.add(("java-gradle", ctx.rel))
    lowered = text.lower()
    framework, role = _text_has(lowered, _JVM_VOCABULARY)
    android = framework == "android"
    wrapper = ctx.find_up_file("gradlew")
    gradle = "./gradlew" if wrapper else "gradle"
    kotlin = (
        "build.gradle.kts" in build_names
        or "org.jetbrains.kotlin" in lowered
        or "kotlin(" in lowered
    )
    lint = next((f"{gradle} {task}" for token, task in _GRADLE_LINTERS if token in lowered), None)

    pins = Pins()
    ctx.pin_file(pins, "java", ".java-version")
    ctx.pin_tool_versions(pins, "java", "java")
    for pattern in _GRADLE_JAVA_RES:
        match = pattern.search(text)
        if match:
            pins.add(
                "java",
                match.group(1),
                ctx.path_of(build_names[0] if build_names else settings_names[0]),
            )
            break
    properties = ctx.find_up("gradle/wrapper/gradle-wrapper.properties")
    if properties is not None:
        match = _GRADLE_WRAPPER_RE.search(properties[1])
        pins.add("gradle", match.group(1) if match else None, properties[0])
    catalog = ctx.find_up("gradle/libs.versions.toml")
    if android:
        source = ctx.path_of(build_names[0] if build_names else settings_names[0])
        sdk = _ANDROID_COMPILE_SDK_RE.search(text)
        if sdk is None and catalog is not None:
            sdk = _CATALOG_SDK_RE.search(catalog[1])
            source = catalog[0] if sdk else source
        pins.add("android-platform", sdk.group(1) if sdk else None, source)
        tools = _ANDROID_BUILD_TOOLS_RE.search(text)
        pins.add("android-build-tools", tools.group(1) if tools else None, source)
    registries = ["repo.maven.apache.org", "plugins.gradle.org", "plugins-artifacts.gradle.org"]
    if android:
        registries += _GRADLE_ANDROID_REGISTRIES
    flavors = "productflavors" in lowered.replace(" ", "")
    if android:
        test = f"{gradle} test" if flavors else f"{gradle} testDebugUnitTest"
        # Android lint and a debug assemble (resources, manifest merge, dexing) are checks of their
        # own; instrumented tests (connectedAndroidTest) need an emulator and are never run.
        lint = lint or f"{gradle} lintDebug"
        if "google-services" in lowered and not ctx.has("google-services.json"):
            ctx.scan.warn(
                f"{ctx.path_of('build.gradle')}: the google-services plugin needs "
                "google-services.json, which is not committed: the build will fail without it"
            )
    else:
        test = f"{gradle} test"
    component = _build(
        ctx,
        pins,
        toolchain="java-gradle",
        language="kotlin" if kotlin else "java",
        package_manager="gradle",
        role=role,
        framework=framework,
        lockfile=ctx.path_of("gradle.lockfile") if ctx.has("gradle.lockfile") else None,
        install=f"{gradle} dependencies",
        lint=lint,
        test=test,
        registries=registries,
        needs_device_sdk=android,
        evidence=[ctx.path_of(n) for n in (*build_names, *settings_names)]
        + ([wrapper] if wrapper else []),
    )
    if android:
        component = component.model_copy(update={"typecheck_command": f"{gradle} assembleDebug"})
    return [component]


# ----- .NET -----------------------------------------------------------------------------------


def detect_dotnet(ctx: DirContext) -> list[StackComponent]:
    projects = ctx.matching(".csproj")
    if not projects:
        if ctx.matching(".sln"):
            ctx.scan.solution_dirs.append(ctx)
        return []
    text = "\n".join(ctx.read(name) or "" for name in projects)
    pins = Pins()
    global_json = ctx.find_up("global.json")
    if global_json is not None:
        sdk = mapping(json_object(global_json[1])).get("sdk")
        pins.add("dotnet", first_version(mapping(sdk).get("version")), global_json[0])
    target = _DOTNET_FRAMEWORK_RE.search(text)
    pins.add("dotnet", target.group(1) if target else None, ctx.path_of(projects[0]))
    mobile = bool(re.search(r"<UseMaui>\s*true|net\d+\.\d+-(android|ios)", text, re.IGNORECASE))
    framework: str | None = None
    role: Role = "unknown"
    if mobile:
        framework, role = "maui", "frontend"
    elif "Microsoft.NET.Sdk.BlazorWebAssembly" in text:
        framework, role = "blazor", "frontend"
    elif "Microsoft.NET.Sdk.Web" in text:
        framework, role = "aspnet", "backend"
    elif "Microsoft.NET.Test.Sdk" in text or not re.search(r"<OutputType>\s*(Win)?Exe", text):
        role = "library"
    lockfile = ctx.path_of("packages.lock.json") if ctx.has("packages.lock.json") else None
    return [
        _build(
            ctx,
            pins,
            toolchain="dotnet",
            language="csharp",
            package_manager="dotnet",
            role=role,
            framework=framework,
            lockfile=lockfile,
            install="dotnet restore",
            lint="dotnet format --verify-no-changes",
            test="dotnet test",
            registries=["api.nuget.org"],
            needs_device_sdk=mobile,
            evidence=[ctx.path_of(name) for name in projects[:8]],
        )
    ]


def dotnet_solution_fallback(contexts: Iterable[DirContext]) -> list[StackComponent]:
    """A solution file with no project file anywhere: one component per solution directory."""
    components = []
    for ctx in contexts:
        solution = ctx.matching(".sln")[0]
        components.append(
            _build(
                ctx,
                Pins(),
                toolchain="dotnet",
                language="csharp",
                package_manager="dotnet",
                install="dotnet restore",
                lint="dotnet format --verify-no-changes",
                test="dotnet test",
                registries=["api.nuget.org"],
                evidence=[ctx.path_of(solution)],
            )
        )
    return components


# ----- Ruby -----------------------------------------------------------------------------------


def detect_ruby(ctx: DirContext) -> list[StackComponent]:
    text = ctx.read("Gemfile") or ""
    gems = {g.lower() for g in _GEM_RE.findall(text)}
    framework, role = _classify(gems, _RUBY_VOCABULARY)
    if framework is None and ctx.matching(".gemspec"):
        role = "library"
    pins = Pins()
    ctx.pin_file(pins, "ruby", ".ruby-version")
    ctx.pin_tool_versions(pins, "ruby", "ruby")
    match = _RUBY_VERSION_RE.search(text)
    pins.add("ruby", match.group(1) if match else None, ctx.path_of("Gemfile"))
    if "rspec" in gems or "rspec-rails" in gems or (ctx.directory / "spec").is_dir():
        test = "bundle exec rspec"
    elif "minitest" in gems or "rake" in gems or (ctx.directory / "test").is_dir():
        test = "bundle exec rake test"
    else:
        test = None
    lockfile = ctx.path_of("Gemfile.lock") if ctx.has("Gemfile.lock") else None
    return [
        _build(
            ctx,
            pins,
            toolchain="ruby",
            language="ruby",
            package_manager="bundler",
            role=role,
            framework=framework,
            lockfile=lockfile,
            install="bundle install",
            lint="bundle exec rubocop" if "rubocop" in gems else None,
            test=test,
            registries=["rubygems.org", "index.rubygems.org"],
            evidence=[ctx.path_of("Gemfile")],
        )
    ]


# ----- PHP ------------------------------------------------------------------------------------


def detect_php(ctx: DirContext) -> list[StackComponent]:
    data = json_object(ctx.read("composer.json"))
    if data is None:
        ctx.scan.warn(f"unreadable manifest: {ctx.path_of('composer.json')}")
        data = {}
    require = mapping(data.get("require"))
    dev = mapping(data.get("require-dev"))
    names = dependency_names(require, dev)
    framework, role = _classify(names, _PHP_VOCABULARY)
    if framework is None and data.get("type") == "library":
        role = "library"
    pins = Pins()
    ctx.pin_file(pins, "php", ".php-version")
    ctx.pin_tool_versions(pins, "php", "php")
    pins.add("php", first_version(require.get("php")), ctx.path_of("composer.json"))
    if "pestphp/pest" in names:
        test = "vendor/bin/pest"
    elif "phpunit/phpunit" in names:
        test = "vendor/bin/phpunit"
    else:
        test = None
    if "phpstan/phpstan" in names:
        lint = "vendor/bin/phpstan analyse"
    elif "squizlabs/php_codesniffer" in names:
        lint = "vendor/bin/phpcs"
    else:
        lint = None
    lockfile = ctx.path_of("composer.lock") if ctx.has("composer.lock") else None
    return [
        _build(
            ctx,
            pins,
            toolchain="php",
            language="php",
            package_manager="composer",
            role=role,
            framework=framework,
            lockfile=lockfile,
            install="composer install --no-interaction",
            lint=lint,
            test=test,
            registries=[
                "repo.packagist.org",
                "packagist.org",
                "api.github.com",
                "codeload.github.com",
            ],
            evidence=[ctx.path_of("composer.json")],
        )
    ]


# ----- Elixir ---------------------------------------------------------------------------------


def detect_elixir(ctx: DirContext) -> list[StackComponent]:
    text = ctx.read("mix.exs") or ""
    framework, role = _text_has(text, _ELIXIR_VOCABULARY)
    deps = set(_MIX_DEP_RE.findall(text))
    pins = Pins()
    ctx.pin_tool_versions(pins, "elixir", "elixir")
    match = _MIX_ELIXIR_RE.search(text)
    pins.add("elixir", match.group(1) if match else None, ctx.path_of("mix.exs"))
    ctx.pin_tool_versions(pins, "erlang", "erlang")
    return [
        _build(
            ctx,
            pins,
            toolchain="elixir",
            language="elixir",
            package_manager="mix",
            role=role,
            framework=framework,
            lockfile=ctx.path_of("mix.lock") if ctx.has("mix.lock") else None,
            install="mix deps.get",
            lint="mix credo" if "credo" in deps else "mix format --check-formatted",
            test="mix test",
            registries=["hex.pm", "repo.hex.pm", "builds.hex.pm"],
            evidence=[ctx.path_of("mix.exs")],
        )
    ]


# ----- Dart and Flutter -----------------------------------------------------------------------


def _fvm_version(value: object) -> str | None:
    if isinstance(value, str) and value.strip() in _FVM_CHANNELS:
        return value.strip()
    return first_version(value)


#: Hosts a ``git:`` dependency in a pubspec may be fetched from (the install proxy lets only these
#: through): a repository on any other host is a credential or trust decision for a person.
_VETTED_GIT_HOSTS = ("github.com", "gitlab.com", "bitbucket.org")
_GIT_HOST_RE = re.compile(r"(?:https?://|ssh://git@|git@)([A-Za-z0-9.-]+)[/:]")


def _dart_git_hosts(ctx: DirContext, *sections: object) -> list[str]:
    """Vetted hosts the project's git dependencies come from; others are reported, not allowed."""
    hosts: list[str] = []
    for section in sections:
        for spec in mapping(section).values():
            git = mapping(spec).get("git") if isinstance(spec, dict) else None
            url = git if isinstance(git, str) else mapping(git).get("url")
            match = _GIT_HOST_RE.match(url) if isinstance(url, str) else None
            if match is None:
                continue
            host = match.group(1).lower()
            if host in _VETTED_GIT_HOSTS:
                if host not in hosts:
                    hosts.append(host)
            else:
                ctx.scan.warn(f"git dependency from a host that is not vetted: {host}")
    return hosts


def detect_dart(ctx: DirContext) -> list[StackComponent]:
    pubspec = yaml_mapping(ctx.read("pubspec.yaml"))
    if pubspec is None:
        ctx.scan.warn(f"unreadable manifest: {ctx.path_of('pubspec.yaml')}")
        pubspec = {}
    dependencies = mapping(pubspec.get("dependencies"))
    names = dependency_names(dependencies, pubspec.get("dev_dependencies"))
    flutter = isinstance(dependencies.get("flutter"), dict)
    tool = "flutter" if flutter else "dart"

    framework: str | None
    role: Role
    if flutter:
        framework, role = "flutter", "frontend"
    else:
        framework = next((_DART_BACKEND[n] for n in _DART_BACKEND if n in names), None)
        if framework:
            role = "backend"
        else:
            role = "unknown" if (ctx.directory / "bin").is_dir() else "library"

    pins = Pins()
    fvmrc = ctx.find_up(".fvmrc")
    if fvmrc is not None:
        pins.add("flutter", _fvm_version(mapping(json_object(fvmrc[1])).get("flutter")), fvmrc[0])
    legacy = ctx.find_up(".fvm/fvm_config.json")
    if legacy is not None:
        pins.add(
            "flutter",
            _fvm_version(mapping(json_object(legacy[1])).get("flutterSdkVersion")),
            legacy[0],
        )
    ctx.pin_tool_versions(pins, "flutter", "flutter")
    ctx.pin_tool_versions(pins, "dart", "dart")
    environment = mapping(pubspec.get("environment"))
    pins.add("dart", first_version(environment.get("sdk")), ctx.path_of("pubspec.yaml"))
    if flutter:
        pins.add("flutter", first_version(environment.get("flutter")), ctx.path_of("pubspec.yaml"))

    git_hosts = _dart_git_hosts(ctx, dependencies, pubspec.get("dev_dependencies"))
    test_dir = ctx.directory / "test"
    has_tests = test_dir.is_dir() and _has_files(test_dir, "_test.dart")
    platform_dirs = any((ctx.directory / d).is_dir() for d in ("android", "ios", "macos"))
    # Generated code the project does not commit: the analyser fails on every missing part file
    # before a line of the change is looked at.
    prepare: list[str] = []
    dev_names = dependency_names(pubspec.get("dev_dependencies"))
    lib = ctx.directory / "lib"
    if "build_runner" in dev_names and not (
        lib.is_dir() and (_has_files(lib, ".g.dart") or _has_files(lib, ".freezed.dart"))
    ):
        prepare.append("dart run build_runner build --delete-conflicting-outputs")
    flutter_section = mapping(pubspec.get("flutter"))
    if flutter and flutter_section.get("generate") is True and ctx.has("l10n.yaml"):
        prepare.insert(0, "flutter gen-l10n")
    component = _build(
        ctx,
        pins,
        toolchain="dart-flutter",
        language="dart",
        package_manager="pub",
        role=role,
        framework=framework,
        lockfile=ctx.path_of("pubspec.lock") if ctx.has("pubspec.lock") else None,
        install=f"{tool} pub get",
        lint=f"{tool} analyze --no-fatal-infos --no-fatal-warnings",
        test=f"{tool} test" if has_tests else None,
        registries=["pub.dev", *git_hosts],
        needs_device_sdk=flutter and platform_dirs,
        evidence=[ctx.path_of("pubspec.yaml")],
    )
    # A member of a pub workspace (``resolution: workspace``) gets its packages from the root.
    root = None
    if pubspec.get("resolution") == "workspace":
        for _directory, rel in list(ctx._ancestors())[1:]:
            if "workspace" in (yaml_mapping(ctx.scan_read(rel, "pubspec.yaml")) or {}):
                root = rel
                break
    return [
        component.model_copy(
            update={
                "prepare_commands": prepare,
                "install_root": root,
                "install_command": None if root is not None else component.install_command,
            }
        )
    ]


# ----- dispatch -------------------------------------------------------------------------------

Detector = Callable[[DirContext], list[StackComponent]]


def _has_requirements(ctx: DirContext) -> bool:
    return bool(_requirement_files(ctx)) or ctx.has("manage.py")


#: ``(trigger, detector)``: the detector runs in every directory where the trigger is true.
DETECTORS: tuple[tuple[Callable[[DirContext], bool], Detector], ...] = (
    (lambda c: c.has("package.json"), detect_node),
    (
        lambda c: (
            c.has("pyproject.toml") or c.has("setup.py") or c.has("Pipfile") or _has_requirements(c)
        ),
        detect_python,
    ),
    (lambda c: c.has("go.mod"), detect_go),
    (lambda c: c.has("Cargo.toml"), detect_rust),
    (lambda c: c.has("pom.xml"), detect_maven),
    (
        lambda c: any(
            c.has(n)
            for n in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")
        ),
        detect_gradle,
    ),
    (lambda c: bool(c.matching(".csproj") or c.matching(".sln")), detect_dotnet),
    (lambda c: c.has("Gemfile"), detect_ruby),
    (lambda c: c.has("composer.json"), detect_php),
    (lambda c: c.has("mix.exs"), detect_elixir),
    (lambda c: c.has("pubspec.yaml"), detect_dart),
)
