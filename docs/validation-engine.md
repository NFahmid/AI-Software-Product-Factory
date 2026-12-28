# Validation configs

The factory judges every engineering run with the commands in a **validation config**: install, lint, test or build commands that run in the sandbox against the code the agent pushed. The result is a fact, not an opinion. The Reviewer agent cannot override it.

The config lives in the factory, never in the target repository. The code under test therefore cannot choose, weaken or skip its own checks.

## Where the file goes

```
validation_configs/<group>/<project>.yaml
```

The path mirrors the GitLab project path: the project `acme/bookreader/bookreader-web` is `validation_configs/acme/bookreader/bookreader-web.yaml`. Ready-made lists to copy are in `validation_configs/examples/`.

- `.yml` is accepted as an alias of `.yaml`: it is the same format. If both exist for one project, loading fails and asks you to keep one.
- Loading is strict. A missing file, a YAML problem or any unknown field is an error that lists every problem. There are no defaults to fall back to.
- No hand-written file for a repository? Onboarding drafts one from the commands the repository declares. A person must approve the draft at the start of delivery, and the factory refuses to use it if its text changes after approval. A hand-written file always wins over a draft.

## Format

```yaml
version: 1
stop_on_failure: false        # default for every check; a failed required check ends the run if true
image: ai-factory-flutter:0.1.0   # optional: the sandbox image for this repository (default: the standard one)

checks:
  - name: lint                # 1-32 letters, digits, _ or -; unique (case-insensitive)
    command: ruff check .     # one plain command; no shell syntax
    required: true            # default true: a failure blocks the CI gate
    timeout_seconds: 120      # default 300, at most 3600 (the sandbox policy's ceiling is lower)
    working_directory: .      # relative POSIX path such as packages/web; default "."
    stop_on_failure: false    # optional per-check override; only valid when required
    kind: lint                # install | lint | test | build | other; default from the name
    network: none             # none (default) | proxy; proxy is only for kind: install
    parallel: false           # default false; true: run together with the neighbouring parallel checks

  - name: test
    command: python -m pytest -q
    timeout_seconds: 600
```

| Field | Meaning |
|---|---|
| `version` | Always `1`. |
| `stop_on_failure` | Whether a failed required check skips the checks after it. A sandbox error always stops the run. |
| `image` | The sandbox image this repository's checks, baseline tests and coding agent run in, as `name:tag`. For a stack the standard image lacks (Flutter). Omit it for the standard image. The sandbox only starts images whose name starts with an allowed prefix (`SANDBOX_IMAGE_ALLOWED_PREFIXES`). |
| `checks` | At least one. They run in order. |
| `name` | Shown in results. Also sets the kind when `kind` is absent: `install`, `lint`, `test` / `tests`, `build`. Anything else is `other`. |
| `command` | A single command, split into arguments without a shell: no pipes, `&&`, redirects, `$VARS` or backticks. Use a script file in the repository if you need more. |
| `required` | Required checks decide the gate. Optional ones only produce warnings. |
| `timeout_seconds` | Per check. Hitting it counts as a failure of kind `TIMEOUT`. |
| `working_directory` | Where the command runs, relative to the repository root. |
| `kind` | What the check is for; it picks the failure category. |
| `network` | `none` (default): no network. `proxy`: through the install proxy, which reaches only the package registries listed in `PREVIEW_EGRESS_ALLOWLIST`. Only an `install` check may use it. |
| `parallel` | `true`: run this check at the same time as the checks right next to it that are also `parallel` (a run of them in the list). Results are still reported in list order, and `stop_on_failure` is applied after the whole group. Not allowed on an `install` check, which writes the dependencies and always runs alone. It is off by default because it is not always faster: two Flutter checks sharing a bind-mounted workspace on Docker Desktop for Windows took 113 s together against 70 s one after the other. Measure before turning it on. |

Every command is also checked by the policy engine (`validation` context): the executable must be allowed, and denied executables and patterns are refused before a container starts.

## Where the commands run

Each check runs as its own container from the sandbox image, with **no network**, a read-only `.git`, and the limits in `policies/security_policy.yaml` (2 GB memory, 2 CPUs, 256 processes by default).

The image (`ai-factory-sandbox`) contains:

- Python 3.12 with `pytest`, `ruff` and `mypy`
- `git` and `ripgrep`
- the `node` binary, **without `npm`**
- the OpenCode agent

So `python -m pytest`, `ruff check .`, `mypy .`, `node --test` and `node --check file.js` work. `yarn` and `pnpm` do **not**, and neither do `npm` and `npx` in the default image: the tools are not in it and there is no network to fetch them. A project that uses npm (JavaScript or TypeScript) is checked in the `ai-factory-node-npm` image (bundle `node-npm`, built from `sandbox/toolchains/node-npm.yaml` with `bash sandbox/bundles/node-npm/build_image.sh`; the CLI offers to build it when a workflow needs it). Its packages are fetched once by the `install` check through the install proxy, and every other check runs offline. A dependency-free JavaScript module can still be checked with `node --test` in the default image.

### Flutter and Dart repositories

The standard image has no Flutter SDK, so a Flutter or Dart repository names its own image, `ai-factory-flutter` (`gtaf_factory/sandbox/bundles/dart-flutter/build_image.sh`, Flutter 3.32.6 by default: match the project's `.fvmrc`). It has the SDK with its engine artifacts already downloaded, the OpenCode agent and `git`. It does **not** have the Android SDK, Gradle or Xcode: `flutter build apk` and `flutter run` cannot run here, and the generated check lists never include them.

Packages come from `pub.dev`, which a check cannot reach. So the config starts with an **install check** that is the only step with a network:

```yaml
image: ai-factory-flutter:0.1.0
checks:
  - {name: install, command: flutter pub get --enforce-lockfile, kind: install, network: proxy}
  - {name: analyze, command: flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings, kind: lint}
  - {name: test,    command: flutter test --no-pub}
```

- The install check runs through the install proxy (the same proxy as the visual preview). Add `pub.dev` to `PREVIEW_EGRESS_ALLOWLIST`; it is in the default list.
- It fetches the packages into a **package cache on a named Docker volume** (`ai-factory-cache-pub`), not into the workspace. The image's `ai-factory.sandbox.cache` label (`pub:/cache/pub:PUB_CACHE`) tells the runner to mount it and to set `PUB_CACHE`. Every later command, the baseline tests and the coding agent run with no network and read the packages from there (`--no-pub`), with the volume mounted **read-only**; only the install step can write to it. Reasons: a volume lives on Docker's own Linux disk, so reading thousands of small package files is several times faster than from a Windows or macOS bind mount (analyze 101 s to about 35 s, test 48 s to about 18 s measured), and the packages downloaded by one run are reused by every other run and repository (install 75 s cold, 8 s warm). To start from an empty cache: `docker volume rm ai-factory-cache-pub` (with no sandbox running). After pulling this change, rebuild the image with `gtaf_factory/sandbox/bundles/dart-flutter/build_image.sh` so it has the label; an image without it behaves as before, with the cache in the workspace.
- A **build** check may also set `network: proxy` (kind `build` only; lint and test never can). It uses the same allow-listed proxy, keeps the check's own memory limit (`memory:`) and is not treated as a setup step: it runs with the other checks, after the install. Use it for a build that fetches something the install did not (a font, a native binary). Keep it `required: false` when the build calls an API that the proxy does not allow (Bookreader-Web).
- With a committed `pubspec.lock`, `--enforce-lockfile` makes the install fail instead of rewriting the lock, so a lock change can never slip into the agent's commit.
- The engineering run performs the install itself before the baseline (a "Install dependencies" phase). The agent is not told to run it.
- `flutter analyze` exits 1 on any info or warning by default, which an established app usually has by the dozen. The lenient flags above make the check block only on errors. Make it stricter in the file if your project is clean.
- `.dart_tool/`, `.pub-cache/`, `.flutter-plugins*` and `build/` (in a Dart project only) are never part of a change.

A repository without a hand-written config gets a drafted one: the first time the factory sees a Dart repository it proposes exactly this (install, `flutter analyze`, `flutter test`) for a person to approve.

## How the checks are used

1. **Before the agent starts (baseline).** The factory runs the repository's **test check** once, to make sure the code was passing before the agent touched it. The test check is the first check whose `kind` (or, without a kind, name) is `test` or `tests`. Without one, the factory falls back to `ENGINEERING_TEST_COMMAND`. A failing baseline stops the run; the error names the command, which check it came from, the exit code and the last lines of output.
2. **While the agent works.** The agent is told every command in the config so it can run the same checks before it finishes.
3. **After the push (CI).** All checks run on the pushed commit. The results are stored as a CI result.
4. **The CI gate** reads that stored result and nothing else:

| Outcome | When | What happens |
|---|---|---|
| `passed` | Every required check passed, and at least one check is required | Review starts |
| `blocked_correctable` | A required check failed or timed out, or was skipped because of one | The workflow goes back to the agent with the failure lines |
| `blocked_non_correctable` | A sandbox error, a policy rejection, no required checks, or a missing or invalid result | The workflow fails |

Failure categories are `INSTALL_FAILURE`, `LINT_FAILURE`, `TEST_FAILURE`, `BUILD_FAILURE`, `COMMAND_FAILURE`, `TIMEOUT`, `POLICY_VIOLATION`, `DOCKER_FAILURE` and `RESOURCE_LIMIT`.

### Exit codes you will see

| Exit code | Meaning |
|---|---|
| 126 | The command exists but cannot be run |
| 127 | The command is not in the sandbox image (the usual cause: `npm`, `npx`, `yarn` or `pnpm`) |
| 137 | The process was killed, usually out of memory |
| 124 or a timeout status | The check hit `timeout_seconds` |

## Host checks (added automatically)

More checks run on the host after the sandbox checks. They are not listed in the file.

- **`ui-consistency`**: compares the added lines with the project's own look (colours, classes, page shell, components). Rules `UI-01` to `UI-08` block; `UI-09` and `UI-10` are advisory. `UI-08` (a component the design names is not used) only advises once the Reviewer's blocking finding, or a person's comment on the merge request, names that component: the review ranks above the design, and demanding the component would leave no version that passes both.
- **`ui-visual`**: renders the changed pages and compares them with reference pages. It runs only when the config has a `preview:` section. A changed page that does not render is opened again as it was before the change; if it failed there too (typically a page that loads data from an API the sandbox cannot reach), it is reported as `not verified`, blocks nothing and is not shown to the vision model.
- **`helper-bypass`** (`HB-01`, `HB-02`): a change that calls `fetch()` with its own authorisation although the project has a shared request helper, or a session story that leaves a file calling `fetch()` around it. Mode: gate `helper_bypass` in `policies/quality_gates.yaml`.
- **`device-tests`**: runs the built APK on a device-test backend. It runs only when the config has a `device_tests:` section; see below.
- **`access-probe`** (`AP-01` to `AP-03`): for a Django project (a `manage.py`), sends every route's methods as anonymous and as a user of each role, on the change and on the base commit, and reports routes that now answer a role they refused (`AP-01`), routes that now refuse a role they answered (`AP-02`) and routes that change data and answer anyone (`AP-03`). It runs `factory_common/access_probe.py` in the sandbox with the project's own Django and the dependencies the install check put in place, in a throwaway in-memory SQLite database; the base commit's files are extracted with `git archive` on the host. A project it cannot set up (missing dependencies, unusual settings) is recorded as skipped, not failed. Mode: gate `access_probe` (advisory by default).

## The `preview:` section (optional)

```yaml
preview:
  install: npm ci --ignore-scripts --no-audit --no-fund   # runs in the preview image, registry access only
  start: npx next dev -p 3000                              # starts the app
  port: 3000
  ready_path: /404                                         # a page that answers once the app is up
  viewports: [[375, 812], [1280, 800]]
  routes: []                                               # extra pages always shown as references
  route_params: {}                                         # values for dynamic segments, e.g. {bookId: "1"}
  env: {}                                                  # public environment for the app, never a secret
  render_network: none                                     # none | proxy
  vision: true                                             # compare screenshots with a vision model
  required: true                                           # false: visual findings never fail CI
```

| Field | Meaning |
|---|---|
| `install`, `start` | Plain commands, run in the preview image (`ai-factory-preview`: Node, npm, Playwright, Chromium). Install goes through the preview proxy, which only reaches the package registry. |
| `route_params` | Pages with dynamic segments such as `/books/[bookId]` can only be opened with a value for each segment; without one they are skipped. |
| `render_network` | `none`: pages render with no network at all. `proxy`: through the preview proxy, for an app that loads data from its own API while rendering. The API's host must be listed in the proxy's `PREVIEW_EGRESS_ALLOWLIST`, or its requests are refused. |
| `env` | Plain values for the app, such as an API address. Never put a secret here: the file is part of the factory repository. |
| `required` | With `false`, a blocking visual finding is reported to the Reviewer but does not block CI. |

The visual check never blocks because of infrastructure: if installation fails, the app cannot be rendered, or the check crashes, it is recorded as skipped.

## Flutter preview (`preview.kind: flutter`)

The web preview starts the app's server and screenshots pages in a browser. A Flutter app cannot be
started that way in the sandbox: its `main()` sets up Firebase, notifications, background fetch and
a SQLite database, none of which exist headless. What does run there is the Flutter SDK's own test
engine, which draws real widgets (the app's theme, fonts and layout code) into images. So a Flutter
repository's screens are drawn by its **widget tests**, which already build each screen with the
providers and sample data it needs.

```yaml
image: ai-factory-flutter:0.1.0     # the config's own image: the preview uses it too
checks: [...]
preview:
  kind: flutter
  test_dir: test                     # where the widget tests live (default "test")
  viewports: [[375, 812]]            # phone-sized by default; each is a separate run
  vision: true                       # one vision-model call per CI iteration
  required: true                     # false: findings only inform the Reviewer
```

What the check does, after the install and checks of the CI step (in the same checkout, so the
packages are already there and nothing needs the network):

1. **Finds the widgets the change touched.** The widget classes (`class X extends ...Widget`) in the
   changed `lib/**.dart` files, narrowed to those whose code the change edited. A change that touches
   no widget (a utility, a model) records no visual check.
2. **Picks the scenes.** The widget tests (`testWidgets`) that draw them: tests the change added or
   edited first, then tests that name a changed widget or import a changed file, at most 8 files.
3. **Draws them.** `flutter test --no-pub` on those files in the repository's image with no network.
   For the run only, the factory writes a `test/flutter_test_config.dart` (and removes it after): it
   loads the app's fonts and the SDK's Roboto and Material icons (otherwise text is drawn as blocks),
   sets the phone-sized screen, and after every `testWidgets` saves a screenshot of its final frame
   and records any framework error. A repository that already has its own `flutter_test_config.dart`
   is not previewed.
4. **Judges.** A scene that could not be drawn is `VIS-01` (blocking). A `RenderFlex overflowed` at
   the phone size is `VIS-03` (blocking), with the fix. Other framework errors are `VIS-02`
   (advisory). Then a vision model looks at the screens against the story's acceptance criteria and
   the design's components (prompt `visual-review-v2`): a requirement that should be visible on a
   screen but is not, content cut off or overlapping, an unreadable label (`VIS-10`; blocking only
   when a person would see at a glance that the screen is wrong).

Like the web check it fails open. It is recorded as **skipped**, with the reason, when:

| Skipped because | What to do |
|---|---|
| `no widget test draws the changed widgets (X, Y)` | Add a `testWidgets` that pumps one of them (with the providers and sample data it needs). This is what makes a change visible to the check |
| `... already exists; the preview does not replace it` | The repository has its own `test/flutter_test_config.dart` |
| `the widget tests produced no screenshots: ...` | The tests did not run: the end of their output is in the message (usually a compile error, which the `test` check also reports) |

The screenshots are kept next to the other visual reports (`UI_PREVIEW_REPORT_DIR`, one folder per
workflow and iteration, a sub-folder per screen size), and the findings are in the CI result for the
Reviewer. The before/after screenshots of local copies and the running-app feature use a browser and
do not apply to a Flutter repository.

## The `device_tests:` section (optional)

On-device tests run on a pluggable backend, after the sandbox checks. The sandbox only **builds** the APK (a `build` check); the backend and its credentials stay on the host, and nothing secret enters a container. Without the section there are no device tests.

```yaml
device_tests:
  backend: firebase            # a registered backend; omitted: the DEVICE_TEST_BACKEND setting
  kind: robo                   # robo (crawls the app, no test code) | instrumentation
  apk: build/app/outputs/flutter-apk/app-debug.apk   # path or glob in the repository (newest match wins)
  test_apk: null               # instrumentation only: the Android test APK
  devices:
    - {model: MediumPhone.arm, version: '34', locale: en, orientation: portrait}
  timeout_seconds: 300
  max_device_minutes: 20       # refuse a config that could use more device time per run
  required: false              # false: findings are reported, never block
```

| Field | Meaning |
|---|---|
| `backend` | Name in the registry (`device_testing/registry.py`). `fake` is built in (scripted results, for tests and rehearsals). Adding a backend is one module plus one `register_backend` line. |
| `apk`, `test_apk` | Relative paths or globs inside the repository (`..` and absolute paths are refused). With no match the check is **skipped** ("the build check must produce it"). |
| `devices` | 1 to 5 devices; `model` and `version` are the backend's own ids. |
| `max_device_minutes` | Checked when the config loads: devices x whole minutes of `timeout_seconds` must fit. A guard for metered backends. |
| `required` | `false` (default): a Robo test can find crashes unrelated to the change, so findings are advisory first. `true`: a crash or failed test fails CI. |

Results map into the existing gate:

| Outcome | Check status | Category | Gate |
|---|---|---|---|
| every device passed | passed | | passes |
| app crashed or a test failed | failed | `TEST_FAILURE` | correctable (required) or a warning |
| the run did not finish | timed_out | `TIMEOUT` | as for any timed-out check |
| backend unreachable, bad credentials, quota used up, device could not be provisioned | **error** (required) or **skipped** (optional) | `BACKEND_UNAVAILABLE` | **not correctable**: stop and report; no engineering iteration is spent |

The check output lists, per device, the verdict, failing test cases, screenshots, logcat, the video link and the backend's run page. Files are kept under `DEVICE_TEST_ARTIFACTS_DIR` (default `reports/device-tests/<workflow id>/`), so they outlive the CI checkout. Every backend must pass the contract suite in `tests/device_testing/contract.py`.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| `BASELINE_FAILING ... exit code 127` | The test command is not in the sandbox image. Use a command the image has (`node --test`, `python -m pytest`), or add the tool to the image. |
| `BASELINE_FAILING ... exit code 1` | The repository's own tests fail on a clean checkout. Fix them first, or fix the test check's command. |
| `ModuleNotFoundError` or `command not found` in a check | The image does not have it, and checks run with no network. |
| `SETUP_FAILING: installing the dependencies failed ... flutter pub get` | The install proxy did not let the fetch through: check that `pub.dev` is in `PREVIEW_EGRESS_ALLOWLIST` and the preview proxy is running (`docker compose -f sandbox/proxy/docker-compose.sandbox-proxy.yml up -d`). With `--enforce-lockfile` it also fails when `pubspec.lock` does not match `pubspec.yaml`. |
| `flutter: command not found` (exit 127) | The check ran in the standard image. Add `image: ai-factory-flutter:0.1.0` to the config and build the image. |
| `image ... is not allowed` | The image name does not start with a prefix in `SANDBOX_IMAGE_ALLOWED_PREFIXES` (default `ai-factory-sandbox:,ai-factory-flutter:`). |
| `no validation config for repository ...` | Add `validation_configs/<group>/<project>.yaml` (or `.yml`), or approve the generated check list. |
| `two validation configs for repository ...` | Both `.yaml` and `.yml` exist. Delete one. |
| A shell construct is refused when loading | Use one plain command per check; put anything more complex in a script file in the repository. |
