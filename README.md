# Omputer

Monitor OMP sessions on your own PC from an Android phone, answer agent questions, and pick up where you left off in a project.

**No cloud backend, hosted relay, FCM, managed VPN, analytics, or remote UI resources.** The phone connects directly to the PC over HTTPS/WSS. Project memory and the event journal are stored in SQLite on the PC. Device credentials are encrypted using Android Keystore, and previously viewed content is kept in the phone's private cache. Omputer does not change your OMP model provider: a remotely hosted model does not become an offline model by using this application.

The current application interface is in Turkish. This README uses English descriptions and includes the existing interface labels where needed.

Current source: **PC 0.4.0 · Android 1.4.0 (23) · bridge 1.2.0 · OMP 18.20.0**. Completed-answer summaries and persistent unread positions now feed unopened-session previews, a decisions-first Inbox and grouped Android answer notifications. Source gates passed 406 Flutter, 127 Rust library plus 9 binary, and 54 Kotlin tests. The signed phone update preserved pairing/data; bounded USB acceptance used the same physical phone with a separate exact-source test package and isolated real PC service. Source publication does not distribute an APK or activate preserved PC/host processes.

Known physical-phone findings: a legacy project-card preview may include commentary, and returning from a notification to a warm app may show a false history-change warning even when the exact answer opens. Fifteen bounded physical assertions passed; this is not a blanket acceptance pass. See [verification](VERIFICATION.md#november14-pc040--android14023--unread-completed-answers).

**Terminal-question compatibility:** bridge1.1.2 introduced HTML-form asks from terminal OMP18.20.0 through the host's sequential field mode; bridge1.2.0 retains that route. Already-open old terminal processes require their own normal restart at a safe stopping point. See [question delivery report](Raporlar/2026-11-13-omp-soru-iletimi.md).

## Components

- `pc/`: Rust local service and native PC application, with automatic installation/startup, local discovery, phone approval, TLS, device authorization, and session management.
- `bridge/`: TypeScript OMP extension for structured questions and permissions, subagent control, and source-linked checkpoints. It does not use hosted Collab.
- `mobile/`: Flutter Android application with a Kotlin direct-connection service, notification actions, certificate pinning, and protected local credentials.
- `PROTOCOL.md`, `MOBILE-CONTRACT.md`, `AUTO-CONTRACT.md`, `PAIRING-V2.md`: implemented interfaces and trust boundaries.

## First use — no terminal commands

These steps use the local distribution files. The `dist/` directory is not tracked in Git; source-build instructions are below.

1. On your Linux x64 PC, **open `dist/Omputer`**. If your file manager requires it, enable execution permission in the file's properties. The application extracts its bundled OMP runtime, installs itself for your user account, and starts the phone connection. You do not need to install Cargo, Bun, Android Studio, or terminal tooling to run the packaged application.
2. On your Android phone, **install and open `dist/omputer-android.apk`**. You must approve Android's installation prompt for this source. Both devices must be on the same private Wi-Fi or local network.
3. Select the discovered PC on your phone. **Compare the six-digit code on both screens.** Only if they match, check the comparison box on the PC and select **Approve phone** (`Telefonu onayla`). Reject the request if the codes differ.
4. Projects and saved sessions appear automatically. If desired, grant the notification permission requested by Android and keep background connectivity enabled with its visible notification.

Normal use does not require starting a service manually, entering an IP address, pasting JSON, registering projects, or downloading a runtime. Security approval and Android permission prompts are never bypassed automatically. A paired phone can execute code as your PC user account; approve only your own phone.

Closing the PC window does not stop the background service. Startup is configured for subsequent user logins; desktop autostart is used if the user service manager is unavailable. Opening the application again does not create a second service. Recovery uses bounded retries, with connection status and a manual retry action available in the PC application.

The native PC window uses non-blocking presentation so moving it to another Wayland workspace does not stall compositor responsiveness checks while frame callbacks are paused. Repaint timing remains controlled by the application; hiding or closing the window does not suspend the phone service.

If the network blocks discovery, open **If your phone cannot find the PC** (`Telefon bilgisayarı bulamıyorsa`) in the PC application to generate a one-use QR code. On your phone, select **Alternative: scan the PC's QR code** (`Alternatif: bilgisayardaki QR’ı okut`). The QR code is an access secret valid for ten minutes; do not share it. QR pairing cannot bypass guest-network isolation, a firewall, or a missing network route between devices.

## Installation and data locations

Installation is limited to the current user account. Application resources, private service data and desktop/startup integrations use the operating system's per-user directories. Public documentation omits workstation-specific installation and private-state locations. Only files recorded as owned by this installation are updated. Unrelated or locally modified integration files are preserved.

The PC application selects a private IPv4 LAN interface and an available port. It does not automatically bind to a public Internet address or all interfaces. Without a private network, the service runs on loopback and rebinds when a suitable network becomes available. It does not change router, firewall, or VPN settings. The PC identity and certificate survive restarts; an address change is accepted only after the exact stored certificate has been verified.

## Existing and new OMP sessions

The PC application scans configured OMP storage directories and profiles, imports saved JSONL history read-only without modifying the source, and registers project paths automatically. A user-scoped extension loader connects the bridge for future normal OMP launches. The system `omp` executable is not modified.

**Already running processes without the bridge are not injected into or restarted.** Their history remains visible with an explicit unbridged status; live control is not falsely advertised. Inactive saved sessions can be resumed from the phone, but a second resume is rejected while a live ownership lease exists. Disconnecting the phone does not stop work on the PC.

Tümü/Sabitlenen list all sessions of the selected project, including terminal-read-only and closed/archive records. Canlı instead lists only currently connected running/background sessions from every project with project names; carousel selection never narrows it, and disconnection empties it. Finite layered cards use larger project names and recorded continuation previews; they begin slow steps after7idle seconds and stop at the last, without a Play control. Any input pauses and restarts fresh idle after release; hidden, covered, IME and reduced-motion gates prevent catchup. Exact session references and stable incoming-update order remain; full project history is still accessible in Tümü/detail.

PC0.4.0 and Android1.4.0 add completed-answer previews and unread markers even for sessions never opened on this phone. **Gelen kutusu** keeps questions/permissions first, followed by **Yeni yanıtlar** from every project, grouped once per session. Each card shows the latest bounded preview and unread-answer count; tapping opens the exact first unread source. The separate **Okundu işaretle** action acknowledges only the displayed latest revision. Normal reading advances the position only when that answer's end is actually visible on a foreground, uncovered conversation screen—not when Inbox opens or while older history is being read. Initial migration indexes locally stored history, so existing unread history may also appear; no model request or generated summary is involved.

Android uses one grouped answer notification per session, with private lock-screen content and separate durable delivery/read positions. Swiping the notification does not mark a reply read; reconnect retrieves answers missed while offline without needing open transcript caches. Notification scopes cover both decisions and replies. These capabilities require the new PC service as well as the Android package; an older running PC retains previews but exposes the missing unread-index capability. Source/package preparation does not activate a preserved service or install a phone update. See [verification](VERIFICATION.md#november14-pc040--android14023--unread-completed-answers).

The conversation editor and send button stay at the usable bottom above the Android keyboard. Extra tools and attachments scroll separately; on short screens the status/model section also scrolls instead of squeezing the editable field.

The phone offers **Resume session** (`Oturumu sürdür`) only when the service advertises safe resume. A terminal session marked **Open in terminal · read-only on phone** (`Terminalde açık · telefonda salt okunur`) can be inspected, not resumed into a second process. Use **New session in this project** (`Bu projede yeni oturum`) for a separate controllable conversation, or continue the original in its terminal. Valid closed, failed and disconnected saved sessions recover safe resume only after checking the canonical project, actual journal identity and inactive writer lease.

Bridge updates take effect in newly launched OMP processes. A process already running the old extension keeps its module closures even if the desktop package is updated; loading conversation state again is not a reliable hot-code update. Save/close that OMP session normally and resume it in a fresh process when activating a bridge lifecycle fix. Do not start a second writer for its still-open history.

Newer terminal OMP versions use HTML forms for `ask`. The bridge uses OMP's canonical field-by-field mode while connected: form fields arrive in Inbox as sequential choices or text editors, with their context. OMP maps labels back to form values and validates constraints; checkbox groups use repeated toggles and a final Done choice. Whole-form preview and option notes are not available through this route. If local IPC is unavailable, the original terminal form remains available. Loading the saved conversation does not reload extension code; use OMP's normal `/restart` at a safe stopping point, or close/resume normally, after a bridge update.
### Updates and connection recovery

Open the newer PC package to stage it. **Apply update** (`Güncellemeyi uygula`) activates only after the local service confirms that managed OMP children and outstanding commands have finished; it never force-closes terminal conversations. An older service without the safe-update handshake stays on its running release until a normal service restart. Already-running terminal extensions still require their own normal close/resume to load new bridge code. Locally edited startup/integration files are preserved and reported instead of overwritten.

The automatic listener retains a private saved port (8787 on fresh installs, or an explicit existing override). LAN route changes replace only the HTTPS listener/discovery inside the same daemon; pairing identity, local IPC and owned sessions survive. If the port is occupied or a firewall blocks the phone, the app reports the condition rather than silently selecting a different firewall target. It does not weaken firewall policy automatically.

The Android settings footer shows the actual installed version/build. A same-signer `adb install -r` update preserves pairing and private data; do not uninstall or clear data to update. External pairing links always require explicit PC identity/fingerprint and replacement confirmation before changing that trust.

### Color themes and appearance

In **Ayarlar → Görünüm → Renk teması**, choose Adaçayı, Okyanus, Orman, Gece mavisi, Vişne, Kiremit or Mercan. Each has a light and dark appearance; the five-color strips preview the supplied palette. **Omputer** restores the original graphite/fog theme. Selection applies immediately after successful phone-local storage and is available offline.

Light palettes use distinct parchment, powder-blue, moss, yellow-paper, powder-rose, sand and seafoam materials across base, raised and recessed surfaces. The selector follows the existing neumorphic controls: raised when closed, recessed when expanded or pressed, with a recessed selected radio row. Keyboard focus and expanded-state semantics remain.

The Home sun/moon control stays in place and changes only appearance, not palette. **Aydınlık / karanlık** in Settings retains **Sistemle aynı**. Both preferences persist independently across application restarts and pairing changes; they do not change permissions, project data or running work. See the [theme verification record](VERIFICATION.md#november-14--android-131-selectable-palettes-and-neumorphic-selector).


Offline project data and recently opened pages use a bounded disposable cache, not a second authoritative history store. Reconnect loads a fresh authenticated snapshot and reloads open conversations. A process death can lose the newest debounced cache checkpoint; PC history and committed credentials are unaffected. The PC coalesces superseded full message revisions but retains unique history, decisions and command outcomes; total PC history is not arbitrarily capped.

Android 1.1.1 keeps cached startup and durable drafts independent of a slow connection bootstrap. Uncertain operation outcomes reconcile in the background after the saved view becomes usable; no unknown command is automatically resubmitted.

The November 4 packages include the October 29 unknown-outcome, safe operation-retention, new-session UUID, large bridge-response and restore-epoch fixes. They additionally prevent overlapping composer submissions, cross-pair decision/share state, reopened acknowledged decisions and stale archive ownership replacement. Local maintenance cannot release another operation's reservation, and interrupted restore rollback can continue startup. PC/bridge and Android updates are required together; existing running processes do not acquire these fixes merely because `dist/` was rebuilt.


## Project continuity

The application distinguishes two sources of context:

1. **Recent activity:** the user's goal, the latest final assistant response, and the next task, with the source session and timestamp. An agent turn ending does not mean the project is complete.
2. **Persistent memory:** the goal, summary, next step, and decisions. The `omputer_checkpoint` tool reports success only after local persistence is acknowledged. Memory can also be edited on the phone and linked to a source session. No extra model request or automatic cloud summary is introduced.

From a session, open the command catalog or structured controls to inspect queues, branches, plans, goals, side questions, owned agents/jobs, models, effort and usage. Local settings/account/skill administration and supported modes use the running runtime's actual APIs, exact catalog/writer identity and explicit effect confirmation. Unknown slash names never fall back to model prompts or a terminal. Protected input/private authorization context stays outside durable drafts, operations and journals; browser opening requires a visible gesture, and provider security decisions are never approved automatically. Hosted sharing/collaboration remains unavailable. Idle-only operations reject unsettled work instead of interrupting it silently.

Journal entries and owned-child transcripts have explicit next-page controls. Child history uses exact byte cursors, preserves complete UTF-8 records and reports oversized individual records rather than skipping them. Reading another session's or sibling's child history is rejected.

Use project file browsing, changes/diff and transcript search for read-only inspection. Export creates a bounded, redacted text copy for the Android share chooser; review it before sharing because conversation text can contain secrets. Memory edits detect revision conflicts and preserve revision history rather than overwriting a newer checkpoint.

Composers keep identity-scoped local drafts and prepared image bytes across process restarts. Pick an image, take an explicitly permissioned photo or receive a system share, then choose when to send; imports do not submit automatically. Shared-image notices preserve the reading route and typed text; select **Paylaşılan görselleri ekle** in the intended conversation to add them explicitly. Limits are eight images / 2 MiB aggregate and 1 MiB per image. Storage failures are visible, not reported as a saved draft. Durable UUID operation records distinguish accepted/running, final and unknown outcomes; consult the operation result rather than blindly resending an uncertain action.

In PC settings, inspect running/staged component diagnostics and update blockers. Save/close idle managed sessions explicitly before applying an update; external terminal writers must be closed normally by their owner. Local backups and scheduled same-computer restore preserve the current PC identity and device revocations, never replay commands and never overwrite original terminal journals. They are not a cloud backup or a way to migrate credentials.

### Optional encrypted recovery archives

`scripts/omputer_nas_backup.py` archives **completed, immutable migration/update recovery sets**, not the live database or every chat session. Provision a private configuration, dedicated GPG signing/encryption key, independently recoverable password-protected key export and an initialized CIFS store before use. The utility does not install mounts, rotate application credentials or change the application's state directory.

```sh
python3 scripts/omputer_nas_backup.py --config /absolute/private/config.json status
python3 scripts/omputer_nas_backup.py --config /absolute/private/config.json register /absolute/closed/update-set --kind update
python3 scripts/omputer_nas_backup.py --config /absolute/private/config.json run
python3 scripts/omputer_nas_backup.py --config /absolute/private/config.json restore ARCHIVE_ID --destination /absolute/new/local/restore
```

Registration seals hashes and metadata only after producers finish; never register a set that will still change. Completed migration snapshots can be admitted by their successful version marker. `run` pins the exact CIFS store, encrypts before network transfer, authenticates readback and verifies a local manifest/SQLite restore before pruning older registered sources. At least one newest healthy recovery point stays local. Missing mounts, changed sources and failed verification retain unverified source data; partial files are never complete archives. Signed encrypted recovery kits preserve the helper/catalog for SSD-loss recovery. Unchanged runs skip repeated large transfers; no automatic NAS pruning or routine live-data backup is provided. `restore` never overwrites an existing directory or activates a database in the running application.

When `vault_root` and explicit `vault_report_roots` are configured, every `run` first writes a deterministic daily pre-archive report and updates bounded managed blocks in the vault/report indexes. Only direct dated Markdown reports from those allowed directories are linked; transcript content, live databases, private backups and source trees are not summarized or scanned. Existing human text remains outside the managed blocks. A missing/unsafe/concurrently changed report or index aborts before NAS activity. After the archive step, the same daily report records its observed result; report preparation is never presented as completed transfer. The installed user timer uses the maintained `scripts/systemd/omputer-nas-backup.timer` template: `OnCalendar=daily`, `Persistent=true`, `WakeSystem=false`, one-minute accuracy and no random delay. A missed wall-clock day is caught up once on the next timer activation or resume without requiring 24 awake hours in one boot. The PC is not woken to archive, and calendar days are not an exact 24-hour minimum between executions. Failed archive attempts retain local data; persistence tracks triggers, not successful completion, so failure retry remains the next daily trigger or an explicit operator run. New sets keep the existing local-source safety rules.

Run the archive-only regressions with `python3 -m unittest discover -s scripts -p "test_omputer_*.py" -v`. They require Linux, GPG and zstd; the timer cases additionally require an active user-systemd manager and `systemd-analyze`. Archive/vault cases use private temporary state and synthetic keys; timer cases redirect the target to disposable marker services. The timer template assumes a separately provisioned `omputer-nas-backup.service` invoking this utility under the configured user. Review the exact archive and retention scope before installing or enabling a scheduler: persistent catch-up can start work immediately. No workstation configuration, encryption/recovery material, local receipts or report contents are distributed with these sources.

## Notifications and connection limits

Enable **Notification permission** (`Bildirim izni`) and **Background connection** (`Arka plan bağlantısı`) in the Android application. A connected-device foreground service maintains the direct WSS connection with a persistent visible notification. Short text/editor responses can be sent from Android notifications; multi-select questions and permissions open in the application with their context. Permission notifications do not offer blind lock-screen approval.

Doze may restrict network and CPU access. Review Android's battery-optimization settings from the application; continuous real-time access has a battery cost. Delivery is not guaranteed after force-stop, without network access, or while the PC is off or asleep. When connectivity returns, events and current state are refreshed; stale answers are not executed again.

Access outside your local network requires your own WireGuard/router VPN or another securely reachable route. Omputer does not configure router ports, firewalls, or VPNs. An unreachable PC behind CGNAT cannot be reached without another reachable endpoint or a relay; no hosted relay is provided. Prefer your own VPN rather than exposing the service directly to the public Internet.

## Building the Android application

Build requirements: Flutter stable, JDK 17, Android SDK 36, and NDK 28.2.13676358. Build tools can be installed separately without replacing project or system runtimes.

```sh
sh scripts/build-android.sh
# Alternatively, with a standard Flutter installation:
cd mobile
flutter pub get
flutter analyze
flutter test
flutter build apk --debug
```

Debug APK: `mobile/build/app/outputs/flutter-apk/app-debug.apk`.
Optimized APK: `mobile/build/app/outputs/flutter-apk/app-release.apk`.

Local distribution files are `dist/omputer-android.apk` (arm64 + x86_64, optimized and signed with the local release key) and `dist/Omputer` (Linux x64 native application with the runtime and bridge embedded). Checksums are stored in `dist/SHA256SUMS`. These generated files are not included in the source repository.

Release signing requires a separately protected local identity. Keep its directory owner-only and key/password files, including the ignored `mobile/android/key.properties`, owner-only. The key is not uploaded to another service. Back up the signing identity securely: if it is lost, updates cannot be installed over the existing application using the same identity. Debug and release signatures differ; switching from a debug installation requires uninstalling it and pairing again.

To build a release on another machine, configure `storeFile`, `storePassword`, `keyAlias`, and `keyPassword` in `mobile/android/key.properties`, then run `sh scripts/build-android.sh --release`. A debug key is not silently substituted for a release key.

## Developer builds and diagnostics

This section is for building from source, not end-user setup. Building requires Linux, Rust/Cargo, the private Bun1.4.4 runtime and pinned OMP18.20.0 sources:

```sh
sh scripts/package-desktop.sh
sh scripts/build-android.sh --release --target-platform android-arm64,android-x64
```

The desktop packaging script creates the embedded OMP runtime and bridge archive and writes `dist/Omputer`. A plain Cargo build without embedded resources is for development only. Explicit CLI subcommands listed by `omputer --help` are optional diagnostics; launching without a subcommand opens the native application. Use `OMPUTER_STATE_DIR` or `--state-dir` for isolated test data. The old manual service-installation script has been removed; the application owns installation and startup.

The source bootstrap is `sh bridge/bootstrap.sh` against OMP v18.20.0 commit `c308970263ae13744ea15ab67302e3dac840e266`; select a separate source checkout with `OMPUTER_OMP_SOURCE` when needed. It stages every runtime patch target against the pristine baseline before merging and rejects conflicts without overwriting private edits. The old18.10 source tree is not migrated in place. Matching-version native addons and frozen dependencies are required. Packaging pins private Bun1.4.4, bounds resources/deadlines and uses locked Cargo dependencies. Existing host closures cannot be hot-upgraded; load new code only at a normal restart boundary.

On a workstation running OMP and an Android emulator, build serially rather than starting Rust, Android and runtime compilation together. The October 17 investigation observed `systemd-oomd` terminate the terminal's entire process scope under combined RAM/swap pressure. Recovery builds used separate user services with `CARGO_BUILD_JOBS=1`, explicit memory/swap ceilings and low CPU priority. Finish Android before Rust packaging, and do not retain its Gradle daemon: this project disables the persistent daemon, parallel workers and the separate Kotlin compiler JVM. Do not disable system OOM protection or treat an emulator passing as physical-phone proof.
The bounded Android build runs Flutter tests with `--concurrency=1`. A previous concurrent run stalled under its memory ceiling; the complete serial run passed. The earlier stall's exact cause is not established, so no product deadlock fix is claimed. Long verification services should also have a service-level deadline, because stopping the `systemd-run` client alone does not reliably retire its child unit.

## Security and verification

Discovery is not authorization. Initial pairing requires two-sided v2 commit/reveal and human comparison of the codes; the alternative QR flow carries a one-use access secret. Subsequent connections pin the exact TLS certificate. Arbitrary self-signed certificates are not accepted, and identities are never silently rotated. Only device-token hashes are stored on the PC; revocation closes the device's stream. Linux `openat2 RESOLVE_BENEATH` confines file reads to registered project roots. Interaction IDs, deadlines, and first-valid-response arbitration handle competing desktop/phone answers. API keys and provider transport details are excluded from snapshots; conversation content is sent to the paired phone.

See [VERIFICATION.md](VERIFICATION.md) for exercised checks and their limits. Emulator results do not establish physical-device battery or Doze behavior.

Project work reports: [Raporlar](Raporlar/README.md). Current revision: [November13 — Restored layered cards, slider-only Home and neumorphic forms](Raporlar/2026-11-13-perspektif-kartlar-ve-birlesik-sekmeler.md#127--katmanlı-kartları-geri-alma-ve-neumorphic-hizalama). Earlier UI milestones: [Phone logo and adaptive icon](Raporlar/2026-11-13-telefon-logo-ve-adaptif-ikon.md), [Phone Home and physical delivery](Raporlar/2026-11-13-telefon-ana-sayfa-ve-gorunum-plani.md), [compact AI turns](Raporlar/2026-11-13-proje-kartlari-ve-kompakt-turn.md), [whole-application neumorphic system](Raporlar/2026-11-13-butunsel-neumorphic-ui.md), [rotating projects/working avatar](Raporlar/2026-11-13-donen-projeler-ve-calisan-avatar.md) and [neumorphic message input](Raporlar/2026-11-13-neumorphic-mesaj-alani.md). Phone-only scope; tablet work excluded. [Remaining work/build plan](Raporlar/2026-11-13-eksikler-ve-build-plani.md) · [PC activation](Raporlar/2026-11-05-pc-aktivasyonu-ve-telefon-kabulu.md).
