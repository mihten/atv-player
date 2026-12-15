import SwiftUI

/// Quick menu over the player: Close menu, Volume (ATV-Server only), ♥ Love, shuffle, Queue (opens the full queue), the lyrics / subtitle track,
/// audio output (Apple TV / ATV-Server), Soundbar (Apple TV sound + a soundbar found: opens the Soundbar page with its
/// volume, AMBEO, AMBEO level, sound mode, night mode and voice enhancement), equalizer, loudness, boost and the version of the song. Opens on a click of
/// the centre button with Close menu focused (owner, 0.19.1; row clicks are ignored for a moment so the opening click
/// never closes it again); ▲▼ moves between rows, Back closes it, ⏯ keeps pausing / resuming.
/// Row kinds: toggle (click flips), ◀▶ value (◀ previous / ▶ next, stop at the ends), ◀▶ level bar (Volume, Boost),
/// inline list (click opens a short list under the row; ▲▼ picks, click confirms, Back closes only the list).
/// The rows are full-width buttons in one column, so ◀▶ never has a focusable neighbour and reaches onMoveCommand.
///
/// Height (1080p safe area = 960 pt): rows ~52 pt (30 pt text + 2 × 8) + 6 spacing. 11 rows + title + hint + padding
/// ≈ 64 + 29 + 11 × 52 + 12 × 6 + 30 ≈ 767 pt; an open list adds ≤ 166 pt (≈ 4 entries of 41 pt, it scrolls inside)
/// ≈ 933 pt at most (11 rows only with the Volume row = ATV-Server; 10 rows otherwise ≈ 875 pt).
struct QuickPanel: View {
    @EnvironmentObject var connection: ServerConnection
    @EnvironmentObject var engine: PlayerEngine
    @EnvironmentObject var artwork: ArtworkStore
    @Environment(\.appTheme) private var theme
    @AppStorage(PlayerSettings.subsOnKey) private var subsOn = true
    @AppStorage(PlayerSettings.subLangKey) private var subLang = ""
    @AppStorage(SoundSettings.presetKey) private var eqPreset = "off"
    @AppStorage(SoundSettings.boostKey) private var boost = 0
    @AppStorage(SoundSettings.loudnessKey) private var loudness = SoundSettings.Loudness.raise.rawValue
    @AppStorage(AtvAudio.outputKey) private var soundOutput = AtvAudio.tvOutput
    @ObservedObject private var soundbar = Soundbar.shared
    @FocusState private var focus: Row?
    @FocusState private var listFocus: Int?
    /// The row whose inline list is open (Equalizer / Version / Sound mode).
    @State private var openList: Row?
    /// Main rows, or the Soundbar page (opened from its row).
    @State private var page: Page = .main
    /// Volume set here, shown until the sink's status has caught up (◀▶ can be faster than its answer).
    @State private var volumeEdit: VolumeEdit?
    /// When the panel appeared: the click that opened it must not reach the first row (see `guarded`).
    @State private var openedAt = Date()
    let close: () -> Void
    /// Queue row: the panel closes and the player shows the full queue (0.19.3).
    var openQueue: () -> Void = {}

    enum Row: String {
        case closeMenu, volume, love, shuffle, queue, subtitles, audioOutput, soundbar, equalizer, loudness, boost, version
        case soundbarBack, soundbarVolume, soundbarAmbeo, soundbarLevel, soundbarMode, soundbarNight, soundbarNightLevel
        case soundbarVoice
    }

    enum Page { case main, soundbar }

    struct VolumeEdit: Equatable {
        let percent: Int
        let muted: Bool
        let at: Date
    }

    /// Lyrics / subtitle choices in ◀▶ order: (shown, subsOn, language).
    private static let subtitleChoices: [(String, Bool, String)] = [
        ("File default", true, ""), ("English", true, "eng"), ("Croatian", true, "hrv"), ("Off", false, ""),
    ]

    /// Inline list entries: ≈ 41 pt each, at most ~4 visible (see the height note above).
    private static let entryHeight: CGFloat = 41
    private static let listMaxHeight: CGFloat = 166

    private var shuffleOn: Bool { connection.state?.shuffle == true }
    /// ♥ of the playing item (kept current by the queue state, PlayerEngine.refreshLinks).
    private var lovedOn: Bool { engine.current?.loved == true }
    /// The playing item's versions (song first, then its videos); empty when it has no other version.
    private var versions: [MediaVersion] {
        guard let item = engine.current, item.hasVersions else { return [] }
        return item.versions ?? []
    }
    /// "12 of 58" (the playing entry of the queue), "—" when empty.
    private var queuePosition: String {
        let count = connection.state?.queue?.count ?? 0
        let index = connection.state?.index ?? -1
        guard count > 0 else { return "—" }
        return index >= 0 && index < count ? "\(index + 1) of \(count)" : "\(count)"
    }
    private var loudnessOn: Bool { loudness != SoundSettings.Loudness.off.rawValue }
    private var subtitleIndex: Int {
        guard subsOn else { return 3 }
        return Self.subtitleChoices.firstIndex { $0.1 && $0.2 == subLang } ?? 0
    }
    /// The Volume row exists while the sound plays through atv-audio.
    private var volumeShown: Bool { soundOutput == AtvAudio.sinkOutput && !Config.localMode }
    /// The Soundbar row exists while the Apple TV plays its own sound (TV -> soundbar) and a soundbar was found.
    private var soundbarShown: Bool { soundOutput == AtvAudio.tvOutput && soundbar.base != nil }
    /// (percent, muted) of the sink's output; nil while it has none.
    private var volume: (percent: Int, muted: Bool)? {
        guard let sink = connection.state?.sink, sink.isUsable, let percent = sink.output?.volume else { return nil }
        if let edit = volumeEdit, Date().timeIntervalSince(edit.at) < 1.5 { return (edit.percent, edit.muted) }
        return (percent, sink.output?.muted == true)
    }

    var body: some View {
        let accent = theme.accent(artwork.palette)
        VStack(alignment: .leading, spacing: 6) {
            Text(page == .soundbar ? "SOUNDBAR" : "QUICK MENU").font(theme.eyebrow(24)).tracking(5).foregroundStyle(accent)
            if page == .soundbar {
                soundbarRows
            } else {
                playbackRows
                soundRows
                otherRows
            }
            Text(openList == nil ? "Click changes  ·  ◀ ▶ adjust  ·  Back closes  ·  ⏯ pauses"
                                 : "▲ ▼ picks  ·  Click confirms  ·  Back closes the list")
                .font(theme.font(20)).opacity(0.5).padding(.top, 6)
        }
        .padding(.horizontal, 44)
        .padding(.vertical, 32)
        .frame(width: 760)
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 30, style: .continuous))
        .focusSection()
        .onAppear {
            openedAt = Date()
            focus = .closeMenu  // the first row (a click right after opening is ignored, see `guarded`)
            if soundOutput == AtvAudio.tvOutput { soundbar.refresh() }
        }
        .onExitCommand {
            // Back closes only an open list, then the Soundbar page, then the panel.
            if openList != nil { closeList() } else if page == .soundbar { closeSoundbar() } else { close() }
        }
        .onPlayPauseCommand { engine.togglePlay(source: "quick-panel") }
        .onChange(of: engine.current?.id) {
            if openList == .version { closeList() }  // another item: its versions differ
        }
        .onChange(of: versions.isEmpty) {
            if openList == .version, versions.isEmpty { closeList() }  // nothing left to pick: rows usable again
        }
    }

    // Rows in three parts (keeps body small for the type checker); the VStack lays them out as one list.
    @ViewBuilder private var playbackRows: some View {
        row(.closeMenu, "Close menu", "xmark", "") { close() }
        if volumeShown { volumeRow }
        row(.love, "Love", lovedOn ? "heart.fill" : "heart", lovedOn ? "On" : "Off") {
            guard let item = engine.current else { return }
            connection.command("love", ["id": item.id, "on": !lovedOn])
            log("love \(item.id) -> \(lovedOn ? "off" : "on")")
        }
        row(.shuffle, "Shuffle", "shuffle", shuffleOn ? "On" : "Off") {
            connection.command("shuffle", ["on": !shuffleOn])
        }
        row(.queue, "Queue", "list.number", queuePosition) {
            log("queue opened")
            openQueue()
        }
        let subAt = subtitleIndex
        row(.subtitles, "Lyrics / subtitles", "captions.bubble", Self.subtitleChoices[subAt].0,
            steps: (subAt > 0, subAt < Self.subtitleChoices.count - 1),
            step: { delta in
                let next = subAt + delta
                guard Self.subtitleChoices.indices.contains(next) else { return }
                subsOn = Self.subtitleChoices[next].1
                subLang = Self.subtitleChoices[next].2
                engine.applySettings()  // switches the track without restarting the video
            }, action: {})
    }

    /// Volume: ◀▶ −/+5 % (on the 5 % grid), click = mute / unmute. The sink's output volume (the headphones' own).
    @ViewBuilder private var volumeRow: some View {
        let current = volume
        let percent = current?.percent ?? 0
        row(.volume, "Volume", current?.muted == true ? "speaker.slash.fill" : "speaker.wave.2.fill",
            current.map { "\($0.percent) %" } ?? "—",
            bar: current.map { (Double($0.percent) / 100, $0.muted) },
            steps: (current != nil && percent > 0, current != nil && percent < 100),
            step: { delta in
                guard let current else { return }
                let next = delta > 0 ? min(100, (current.percent / 5 + 1) * 5)
                                     : max(0, ((current.percent + 4) / 5 - 1) * 5)
                setVolume(next, muted: current.muted)
            }, action: {
                guard let current else { return }
                setVolume(current.percent, muted: !current.muted)
            })
    }

    @ViewBuilder private var soundRows: some View {
        // Apple TV / ATV-Server: the same switch as Settings → Sound → Sound output (a click flips it). ATV-Server can
        // only be chosen while its sink is connected.
        let sinkOn = soundOutput == AtvAudio.sinkOutput
        row(.audioOutput, "Audio output", sinkOn ? "headphones" : "tv", sinkOn ? "ATV-Server" : "Apple TV") {
            let next = sinkOn ? AtvAudio.tvOutput : AtvAudio.sinkOutput
            guard sinkOn || connection.state?.sink?.isConnected == true else {
                log("audio output -> ATV-Server refused: not connected")
                return
            }
            soundOutput = next
            log("audio output -> \(next == AtvAudio.sinkOutput ? "ATV-Server" : "Apple TV")")
            engine.soundOutputChanged()
        }
        if soundbarShown {
            row(.soundbar, "Soundbar", "hifispeaker", soundbar.status) { openSoundbar() }
        }
        row(.equalizer, "Equalizer", "slider.vertical.3", SoundSettings.presetName(eqPreset), opens: true) {
            showList(.equalizer, current: SoundSettings.presetChoices.firstIndex { $0.value == eqPreset } ?? 0)
        }
        if openList == .equalizer {
            inlineList(.equalizer, SoundSettings.presetChoices.map { ($0.label, $0.value == eqPreset) }) { index in
                let value = SoundSettings.presetChoices[index].value
                guard value != eqPreset else { return }
                // "custom" without a saved curve plays flat at unity gain (SoundSettings.customValues), as in Settings.
                eqPreset = value
                log("equalizer -> \(value)")
                engine.applySettings()  // new curve on the running player (rebuilds only to / from unprocessed)
            }
        }
        row(.loudness, "Loudness", "waveform", loudnessOn ? "On" : "Off") {
            let on = !loudnessOn
            loudness = SoundSettings.loudnessValue(on: on)
            log("loudness -> \(on ? "on" : "off")")
            engine.applySettings()  // new gain on the running player (rebuilds only to / from unprocessed)
        }
        let range = SoundSettings.boostRange
        let boostNow = min(range.upperBound, max(range.lowerBound, boost))
        row(.boost, "Boost", "speaker.wave.3", SoundSettings.dbLabel(Float(boostNow)),
            bar: (Double(boostNow - range.lowerBound) / Double(range.upperBound - range.lowerBound), false),
            steps: (boostNow > range.lowerBound, boostNow < range.upperBound),
            step: { delta in
                let next = min(range.upperBound, max(range.lowerBound, boostNow + delta))
                guard next != boostNow else { return }
                boost = next
                log("boost -> +\(next) dB")
                engine.applySettings()  // new gain on the running player
            }, action: {})
    }

    @ViewBuilder private var otherRows: some View {
        let list = versions
        row(.version, "Version", "rectangle.stack", list.isEmpty ? "—" : (engine.current?.versionLabel ?? "—"),
            opens: !list.isEmpty) {
            guard let item = engine.current, !list.isEmpty else { return }
            showList(.version, current: list.firstIndex { $0.id == item.id } ?? 0)
        }
        if openList == .version, !list.isEmpty {
            let playing = engine.current?.id
            inlineList(.version, list.map { ("\($0.label) · \($0.isVideo ? "Video" : "Song")", $0.id == playing) }) { index in
                // Once, on confirm: every switch restarts playback.
                guard let item = engine.current, list.indices.contains(index), list[index].id != item.id else { return }
                let next = list[index]
                log("version \(item.id) -> \(next.id) (\(next.label))")
                connection.switchVersion(to: next.id, position: engine.livePosition)
            }
        }
    }

    // MARK: - Soundbar page

    /// Volume (◀▶ −/+1, click = mute), AMBEO on / off, AMBEO level of the current sound mode (◀▶), Sound mode (list),
    /// Night mode on / off, Night level (◀▶), Voice enhancement on / off.
    @ViewBuilder private var soundbarRows: some View {
        let state = soundbar.state
        row(.soundbarBack, "Back", "chevron.left", soundbar.status) { closeSoundbar() }
        row(.soundbarVolume, "Volume", state?.muted == true ? "speaker.slash.fill" : "speaker.wave.2.fill",
            state.map { $0.muted ? "Muted" : "\($0.volume)" } ?? "—",
            bar: state.map { (Double($0.volume) / 100, $0.muted) },
            steps: (state.map { $0.volume > 0 } ?? false, state.map { $0.volume < 100 } ?? false),
            step: { delta in
                guard let state else { return }
                let next = min(100, max(0, state.volume + delta))
                guard next != state.volume else { return }
                soundbar.setVolume(next)
                log("soundbar volume -> \(next)")
            }, action: {
                guard let state else { return }
                soundbar.setMuted(!state.muted)
                log("soundbar mute -> \(state.muted ? "off" : "on")")
            })
        row(.soundbarAmbeo, "AMBEO", "cube.transparent", state.map { $0.ambeo ? "On" : "Off" } ?? "—") {
            guard let state else { return }
            soundbar.setAmbeo(!state.ambeo)
            log("soundbar AMBEO -> \(state.ambeo ? "off" : "on")")
        }
        let levelAt = state.flatMap { current in Soundbar.levels.firstIndex { $0.value == current.level } }
        row(.soundbarLevel, "AMBEO level", "slider.horizontal.3", state.map { Soundbar.levelName($0.level) } ?? "—",
            steps: (levelAt.map { $0 > 0 } ?? false, levelAt.map { $0 < Soundbar.levels.count - 1 } ?? false),
            step: { delta in
                guard let levelAt, Soundbar.levels.indices.contains(levelAt + delta) else { return }
                let next = Soundbar.levels[levelAt + delta].value
                soundbar.setLevel(next)
                log("soundbar AMBEO level -> \(next)")
            }, action: {})
        row(.soundbarMode, "Sound mode", "music.quarternote.3", state.map { Soundbar.modeName($0.mode) } ?? "—",
            opens: state != nil) {
            guard let state else { return }
            showList(.soundbarMode, current: Soundbar.modes.firstIndex { $0.value == state.mode } ?? 0)
        }
        if openList == .soundbarMode, let state {
            inlineList(.soundbarMode, Soundbar.modes.map { ($0.name, $0.value == state.mode) }) { index in
                let value = Soundbar.modes[index].value
                guard value != state.mode else { return }
                soundbar.setMode(value)
                log("soundbar sound mode -> \(value)")
            }
        }
        soundbarExtraRows
    }

    /// Night mode, its level, Voice enhancement (own builder: keeps each body small for the type checker).
    @ViewBuilder private var soundbarExtraRows: some View {
        let state = soundbar.state
        row(.soundbarNight, "Night mode", "moon", state.map { $0.night ? "On" : "Off" } ?? "—") {
            guard let state else { return }
            soundbar.setNight(!state.night)
            log("soundbar night mode -> \(state.night ? "off" : "on")")
        }
        let nightAt = state.flatMap { current in Soundbar.nightLevels.firstIndex { $0.value == current.nightLevel } }
        row(.soundbarNightLevel, "Night level", "moon.stars", state.map { Soundbar.nightLevelName($0.nightLevel) } ?? "—",
            steps: (nightAt.map { $0 > 0 } ?? false, nightAt.map { $0 < Soundbar.nightLevels.count - 1 } ?? false),
            step: { delta in
                guard let nightAt, Soundbar.nightLevels.indices.contains(nightAt + delta) else { return }
                let next = Soundbar.nightLevels[nightAt + delta].value
                soundbar.setNightLevel(next)
                log("soundbar night level -> \(next)")
            }, action: {})
        row(.soundbarVoice, "Voice enhancement", "person.wave.2", state.map { $0.voice ? "On" : "Off" } ?? "—") {
            guard let state else { return }
            soundbar.setVoice(!state.voice)
            log("soundbar voice enhancement -> \(state.voice ? "off" : "on")")
        }
    }

    private func openSoundbar() {
        page = .soundbar
        openedAt = Date()  // the opening click must not reach the page's first row
        soundbar.refresh()
        DispatchQueue.main.async { focus = .soundbarVolume }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { if page == .soundbar, focus == nil { focus = .soundbarVolume } }
    }

    private func closeSoundbar() {
        openList = nil
        page = .main
        DispatchQueue.main.async { focus = .soundbar }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { if page == .main, focus == nil { focus = .soundbar } }
    }

    // MARK: - Pieces

    private func log(_ text: String) {
        connection.send(["type": "log", "message": "quick panel: \(text)"])
    }

    private func setVolume(_ percent: Int, muted: Bool) {
        let edit = VolumeEdit(percent: percent, muted: muted, at: Date())
        volumeEdit = edit
        engine.setSinkVolume(percent, muted: muted)
        log("volume -> \(percent) %\(muted ? " (muted)" : "")")
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) {
            if volumeEdit == edit { volumeEdit = nil }  // from now on the sink's status
        }
    }

    /// Runs a row's action, except within 0.5 s of opening: tvOS may deliver the select of the click that opened the
    /// panel to the newly focused first row (Close menu: it would close at once).
    private func guarded(_ id: Row, _ action: () -> Void) {
        let age = Date().timeIntervalSince(openedAt)
        guard age >= 0.5 else {
            log("select on \(id.rawValue) \(Int(age * 1000)) ms after opening ignored")
            return
        }
        action()
    }

    private func showList(_ id: Row, current: Int) {
        openList = id
        listFocus = nil
        // The rows are disabled while the list is open, so tvOS can only focus inside it; start on the current value.
        // Again after 0.35 s whatever tvOS picked meanwhile (as ChoiceList: an earlier set alone was overridden).
        DispatchQueue.main.async { listFocus = current }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { if openList == id { listFocus = current } }
    }

    private func closeList() {
        guard let id = openList else { return }
        openList = nil
        listFocus = nil
        DispatchQueue.main.async { focus = id }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { if openList == nil, focus == nil { focus = id } }
    }

    /// The list under an Equalizer / Version row: (label, current) entries, at most ~4 visible, scrolls inside. Its own
    /// focus section and the disabled rows keep ▲▼ inside it until it closes.
    private func inlineList(_ id: Row, _ entries: [(String, Bool)], pick: @escaping (Int) -> Void) -> some View {
        ScrollView(.vertical, showsIndicators: false) {
            VStack(spacing: 2) {
                ForEach(entries.indices, id: \.self) { index in
                    Button {
                        closeList()
                        pick(index)
                    } label: {
                        HStack(spacing: 16) {
                            Text(entries[index].0).lineLimit(1)
                            Spacer()
                            if entries[index].1 {
                                Image(systemName: "checkmark").font(.system(size: 22, weight: .semibold))
                            }
                        }
                        .font(theme.font(26))
                        .padding(.horizontal, 24)
                        .frame(maxWidth: .infinity, minHeight: Self.entryHeight - 2, maxHeight: Self.entryHeight - 2)
                    }
                    .buttonStyle(QuickEntryStyle())
                    .focused($listFocus, equals: index)
                    .accessibilityLabel(entries[index].0)
                    .accessibilityValue(entries[index].1 ? "current" : "")
                    .accessibilityIdentifier("quickPanel.\(id.rawValue).entry")  // UI tests
                }
            }
            .padding(.vertical, 4)
            .padding(.horizontal, 12)
        }
        .frame(height: min(Self.listMaxHeight, CGFloat(entries.count) * Self.entryHeight + 8))
        .background(RoundedRectangle(cornerRadius: 14, style: .continuous).fill(Color.white.opacity(0.05)))
        .focusSection()
        .accessibilityIdentifier("quickPanel.\(id.rawValue).list")
    }

    /// One row. `steps` = (◀ possible, ▶ possible) for ◀▶ rows (shown as marks while focused; nil = no ◀▶),
    /// `bar` = (fraction 0…1, dimmed) for level rows, `opens` = click opens an inline list.
    private func row(_ id: Row, _ title: String, _ symbol: String, _ value: String,
                     bar: (Double, Bool)? = nil, steps: (Bool, Bool)? = nil, step: ((Int) -> Void)? = nil,
                     opens: Bool = false, action: @escaping () -> Void) -> some View {
        let focused = focus == id
        return Button(action: { guarded(id, action) }) {
            HStack(spacing: 22) {
                Image(systemName: symbol).frame(width: 44)
                Text(title)
                Spacer(minLength: 12)
                if let bar { LevelBar(fraction: bar.0, dimmed: bar.1) }
                if let steps, focused {
                    Image(systemName: "chevron.left").font(.system(size: 20, weight: .bold)).opacity(steps.0 ? 0.9 : 0.2)
                }
                Text(value).bold().monospacedDigit()
                if let steps, focused {
                    Image(systemName: "chevron.right").font(.system(size: 20, weight: .bold)).opacity(steps.1 ? 0.9 : 0.2)
                }
                if opens {
                    Image(systemName: openList == id ? "chevron.up" : "chevron.down")
                        .font(.system(size: 20, weight: .bold)).opacity(0.6)
                }
            }
            .font(theme.font(30, .medium))
            .padding(.horizontal, 28)
            .padding(.vertical, 8)
            .frame(maxWidth: .infinity)
        }
        .buttonStyle(QuickRowStyle(open: openList == id))
        .focused($focus, equals: id)
        .disabled(openList != nil)  // an open list keeps the focus (▲▼ stay inside it)
        .onMoveCommand { direction in
            guard let step else { return }
            switch direction {
            case .left: step(-1)
            case .right: step(1)
            default: break
            }
        }
        .accessibilityLabel(title)
        .accessibilityValue(value)
        .accessibilityIdentifier("quickPanel.\(id.rawValue)")  // UI tests
    }
}

/// Ten segments for a level (Volume, Boost); `dimmed` (muted) keeps the length so the level that comes back shows.
private struct LevelBar: View {
    let fraction: Double
    let dimmed: Bool

    var body: some View {
        let lit = Int((min(1, max(0, fraction)) * 10).rounded())
        HStack(spacing: 4) {
            ForEach(0..<10, id: \.self) { i in
                RoundedRectangle(cornerRadius: 2, style: .continuous)
                    .frame(width: 9, height: 22)
                    .opacity(i < lit ? (dimmed ? 0.35 : 1) : 0.18)
            }
        }
        .accessibilityHidden(true)
    }
}

/// Quick panel row: a platter like the system button's (white with dark text when focused) without the system style's
/// own tall insets, so the row is only as high as its text plus the label padding. `open`: its inline list is open.
private struct QuickRowStyle: ButtonStyle {
    var open = false

    func makeBody(configuration: Configuration) -> some View {
        QuickRowBody(configuration: configuration, open: open)
    }
}

private struct QuickRowBody: View {
    let configuration: ButtonStyleConfiguration
    let open: Bool
    @Environment(\.isFocused) private var focused
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        configuration.label
            .foregroundStyle(focused ? Color.black : Color.white)
            .background(RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(focused ? Color.white : Color.white.opacity(open ? 0.22 : 0.08)))
            .opacity(enabled || open ? 1 : 0.45)
            .scaleEffect(configuration.isPressed ? 0.98 : (focused ? 1.03 : 1))
            .shadow(color: .black.opacity(focused ? 0.35 : 0), radius: 14, y: 8)
            .animation(.easeOut(duration: 0.15), value: focused)
            .animation(.easeOut(duration: 0.1), value: configuration.isPressed)
    }
}

/// Inline list entry: like a row, smaller, no scale (the list scrolls inside a fixed height).
private struct QuickEntryStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        QuickEntryBody(configuration: configuration)
    }
}

private struct QuickEntryBody: View {
    let configuration: ButtonStyleConfiguration
    @Environment(\.isFocused) private var focused

    var body: some View {
        configuration.label
            .foregroundStyle(focused ? Color.black : Color.white)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(focused ? Color.white : Color.clear))
            .opacity(configuration.isPressed ? 0.8 : 1)
            .animation(.easeOut(duration: 0.12), value: focused)
    }
}

/// Small shuffle state icon for the player's info lines (lit = on), and a ♥ when the playing item is loved.
struct PlayModeIcons: View {
    @EnvironmentObject var connection: ServerConnection
    @EnvironmentObject var engine: PlayerEngine
    var accent: Color = .accentColor
    var size: CGFloat = 24

    var body: some View {
        HStack(spacing: 14) {
            Image(systemName: "shuffle")
                .foregroundStyle(connection.state?.shuffle == true ? accent : Color.secondary.opacity(0.5))
            if engine.current?.loved == true {
                Image(systemName: "heart.fill")
                    .foregroundStyle(accent)
                    .accessibilityLabel("Loved")
            }
        }
        .font(.system(size: size, weight: .semibold))
    }
}
