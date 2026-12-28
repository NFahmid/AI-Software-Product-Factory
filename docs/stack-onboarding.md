# Stack onboarding: making the factory work on any tech stack

The sandbox runs a target repository's checks, its baseline tests and the coding agent. The default
image carries Python tools and Node. When a repository needs another toolchain (Go, Rust, Java, a
Flutter app next to a Go API), the factory sets it up with a person's approval instead of failing.

## Automatic setup (`ENVIRONMENT_AUTO_SETUP=true`, the default)

Connecting a repository should need no hands. With `ENVIRONMENT_AUTO_SETUP` on, the factory takes
every environment decision itself and records it as made by `auto:environment-setup (for <you>)`:

1. **Reading the repository** (repository profile, cached per commit): the check commands come
   from the repository's own files, each with the folder it runs in. A table row naming the
   folder, a `cd backend` line in a code block, `cd x && cmd`, GitLab `before_script: [cd x]` and
   GitHub `working-directory` all count. A command the repository only runs from the root but whose
   project lives in one sub-folder moves there. Development servers, watchers and database admin
   commands (`npm run dev`, `runserver`, `migrate`) are never checks, and a check the repository
   calls advisory (CI `allow_failure`, "advisory" in its docs) never blocks.
2. **The Environment Agent** (`agents/environment/`, a model call) is asked only for folders that
   have a project (a manifest) and no test command in the files. It reads the manifests, CI files
   and README, and proposes checks. Every command it proposes must pass the same rules as one read
   from the files (a known tool, no shell syntax, not a server, an executable the sandbox policy
   allows, a folder that has the project); a refused command goes back to it once with the reason.
3. **The CI check list** is drafted per folder: an install check for each folder whose toolchain
   has one (`npm ci`; `pip install --user -r requirements.txt` into `/workspace/.pydeps`, the
   `PYTHONUSERBASE` of every container), then lint, type checks and tests, each with its
   `working_directory`, in the image that carries every toolchain they need. It is approved
   automatically. A new repository profile whose check list comes out different replaces an older
   draft, so a list drafted before a stack existed is not kept forever.
4. **The install proxy** is opened to the package registries the install checks need (the
   toolchains' `registries:`, never hosts from the repository): the hosts are added to what it
   already allows and only the proxy container is recreated (`orchestrator/environment/
   install_proxy.py`). No `.env` edit, no restart by hand.
5. **A missing stack** (Go, Rust, Java ...) is drafted by the Stack Agent, approved, written,
   built and verified without a question; a stack that fails in the sandbox is revised by the model
   up to twice, then the workflow waits with the reason.
6. **A missing image** is built with its Docker output shown live in the panel.

The engineering run follows the same list: it installs each folder's dependencies in that folder,
and the baseline and the tests after the agent run every required test check (backend and
frontend), so the run is green only when all of them pass.

`ENVIRONMENT_AUTO_SETUP=false` brings back the questions below.

## What the user sees (with `ENVIRONMENT_AUTO_SETUP=false`)

1. The workflow stops at onboarding: *"group/app needs Go, which the sandbox cannot build or test
   yet."* Nothing is marked failed.
2. The factory shows what the repository needs, per component (frontend, backend, ...), and what the
   sandbox lacks.
3. It drafts the sandbox files (a model is asked only for a toolchain the registry does not have)
   and shows them: the full diff, what they widen (executables checks may run, package registries,
   languages), the image name and any warning from the rules.
4. **Approve** writes exactly those files into this repository's `sandbox/` folder. It never commits
   or pushes. It prints the next steps: the one build command, the proxy allow-list line, and the
   `git` commands to push a branch or open a PR/MR.
5. After the user builds the image, **Verify** runs the stack in the sandbox. If it works, the
   workflow continues. If the image is at fault, the failure goes back to the model for a revised
   proposal (a new diff, a new approval).

"Later" at any step leaves everything as it is; the same step is offered the next time the workflow
is opened. `/stacks` lists the stacks the sandbox supports and the proposals so far.

## Where stack knowledge lives

Data, not code. A new stack is new files:

| File | What it holds |
| --- | --- |
| `sandbox/toolchains/<name>.yaml` | one toolchain: tools, executables, install step, junk directories, registries, smoke commands and, for a generated one, its image `layer` |
| `sandbox/bundles/<id>/bundle.yaml` | one image: its toolchains and image name |
| `sandbox/bundles/<id>/Dockerfile`, `build_image.sh` | rendered from the toolchains (a generated bundle) |

`stacks/` reads them (`stacks.registry`), and everything else asks the registry: the languages the
profile accepts, the images the runner may start (`SandboxPolicy.image_allowed_prefixes`), the
executables the security policy lets checks run (merged when the policy loads, with its deny-list
still applying), the junk files the workspace digest ignores, the install step of a draft check list.
The Dart/Flutter stack (hand-written Dockerfile in `sandbox/flutter/`) is described the same way.

A generated image is the default sandbox image plus the toolchains' layers (`stacks.render`), so the
unprivileged user, the coding agent and the read-only-root rules are inherited, never written by a
model. The registry refuses a generated Dockerfile that is not exactly what its toolchains render to.

## Safety rules (enforced in code)

- The model sees only the detected manifest (closed vocabularies: ids, versions, hostnames, paths of
  safe characters), never the repository's own text, so a README cannot talk to it.
- A drafted toolchain is checked by `stacks.validate` before anyone sees it and again before it is
  written: official images only, pinned versions, no pipe into a shell, no download without a
  checksum, no sudo/docker/ssh, no secrets in `env`, no `PATH`/`HOME` overrides.
- A toolchain can only add; a deny-listed executable (`bash`, `curl`, `docker`, ...) in it makes the
  policy refuse to load.
- Only `sandbox/toolchains/*.yaml` and `sandbox/bundles/<id>/{bundle.yaml,Dockerfile,build_image.sh}`
  can be written; never through a symlink, never over an existing file that is not the factory's own
  earlier proposal, and the written registry must load or the files are taken back.
- The sandbox runner never builds or pulls an image (`docker build` stays outside its allow-list). The
  CLI does it instead, on the host and only after asking: before a delivery run it checks that the
  repository's image exists (`cli/image_gate.py`) and, if not, offers to build it from the registry's
  bundle (`orchestrator/stacks/images.py`: any stack, a generated image's base image first). The
  stack gate's "Has the image been built?" step has the same "Build it now" choice. Declining or a
  failed build leaves the workflow unchanged; `bash sandbox/bundles/<id>/build_image.sh` still works.

## After approving

- Restart is not needed for the factory itself: the registry and the policy are reloaded.
- Build the image with the printed command. The first build can take minutes and gigabytes.
- The install proxy's allow-list gets the stack's registries automatically before verification
  (`PREVIEW_EGRESS_ALLOWLIST` is only the starting list).
- Push the files (`sandbox/toolchains/`, `sandbox/bundles/`) so others get the same sandbox.

## What a sandbox image must allow for (learned from a real build)

- `/tmp` and `/home/sandbox` are both mounted `noexec`; only `/workspace` allows execution. A tool
  that builds a program and runs it (Go's test binaries) must have its temp directory there:
  `GOTMPDIR=/workspace` (the directory must already exist, or Go refuses). Verification reports a
  refusal as `EXEC_DENIED`, a fault of the image, never as the repository's own failing test.
- `/workspace` is replaced by the repository when a check runs, so a build step cannot create
  anything under it. A rule refuses such a step.
- The environment (`PATH` above all) is set before the build steps run, so a step can call the
  toolchain it just copied in.
- The install command is written without the lock file flag; the factory adds it when the
  repository has a lock file.

## When the renderer changes

Generated files must be exactly what their toolchains render to, so a renderer improvement makes
them stale and the registry refuses to load. Rewrite them with:

    python -m stacks.regenerate            # rewrites the stale generated files
    python -m stacks.regenerate --check    # lists them, changes nothing (exit 1 if any)

A revision of a stack may replace generated files and the earlier proposal's own toolchain file;
a toolchain file someone edited by hand is never replaced.


## Hardening after the first Java (Maven) run

* **Resume no longer skips the sandbox.** A stack that is written but has not passed its check in
  the sandbox (proposal APPLIED, or FAILED after being applied) does not count as supported; on
  resume the gate runs again and the workflow waits until it passes.
* **Stale images are rebuilt.** Images carry the label `ai-factory.dockerfile.sha256`. If the
  Dockerfile changed (a revision), the image is rebuilt; a generated image built before labels
  existed is rebuilt once.
* **JVM proxy.** During the install step the sandbox sets `JAVA_TOOL_OPTIONS` with the proxy
  (`JAVA_TOOL_OPTIONS` is reserved). Maven needs `-Dmaven.resolver.transport=wagon` and
  `-Djansi.tmpdir=/workspace` in `MAVEN_OPTS`; the install step runs
  `mvn -B -ntp test -Dmaven.test.failure.ignore=true` so offline checks find every plugin.
* **Better revisions.** Stack prompt `stack/2` (sandbox facts, JVM recipe, how to revise);
  failure output is de-noised and paired with the usual cause (`stacks/diagnose.py`); up to 3
  automatic revisions, each told what earlier attempts tried.
* **Environment Agent** (`environment/2`): modules listed by a tested parent build
  (Maven/Gradle/npm/pnpm/Cargo/go.work) are not asked about separately, and build tools that
  stack setup will add (e.g. `mvn`) are accepted as commands.

## Test matrix per stack (no device)

What a repository's check list holds when the stack is drafted automatically, and what runs where. Everything in the "sandbox" column runs with no emulator and no network (only `install` has the proxy).

| Stack | Sandbox checks (drafted) | Host checks | Not run in the sandbox |
|---|---|---|---|
| Flutter app | `flutter pub get --enforce-lockfile` (install), `flutter analyze --no-pub`, `flutter test --no-pub` (unit and widget tests) | `ui-visual` (widgets drawn by the app's own widget tests), `ui-consistency`, `helper-bypass` | `flutter build apk`, `flutter run`, `integration_test` (need the Android SDK and a device) |
| Flutter app's `android/` folder | **none**, unless it has JVM unit tests (`android/app/src/test/**/*.kt` or `*.java`) | | Flutter builds it, not Gradle on its own |
| Native Android (Gradle) | `testDebugUnitTest` (JVM unit tests, Robolectric included; `test` when the project has product flavors), `lintDebug`, `assembleDebug` | `ui-consistency` | `connectedAndroidTest` (needs a device) |
| Java (Maven or Gradle) | the project's own `test`, lint and build tasks | | |
| Node and Python | see the toolchain files in `sandbox/toolchains/` | `ui-visual` for web apps with a `preview:` section | |

Why a Flutter app's `android/` folder gets no Gradle checks: its build files apply the Flutter Gradle plugin, which needs the Flutter SDK path that `flutter pub get` writes to `android/local.properties`, and a Flutter project usually commits no `gradlew`. A bare `gradle test` or `gradle lintDebug` there can never pass (seen on a real Flutter repository). Detection (`agents/stack/detect.py`, `_release_flutter_android`) keeps that component for its toolchain and Android SDK need and drops its commands.

Device tests (`device_tests:` in the validation config, `docs/validation-engine.md`) need an APK. Building it with `flutter build apk --debug` is **not** a sandbox check yet: Gradle must download its distribution, the Android Gradle plugin and the NDK at build time, and the policy lets only the `install` check use the network. Until that is decided, the APK is built outside the sandbox and the `device-tests` host check skips when no APK matches `device_tests.apk`.
