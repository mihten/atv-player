import AVFoundation
import Foundation
import MediaPlayer
import os
#if os(tvOS)
import TVVLCKit
#else
import MobileVLCKit
#endif
import UIKit

/// Playback position for the UI, kept in its own object so only the progress views redraw.
@MainActor
final class PlaybackClock: ObservableObject {
    @Published var position: Double = 0
    @Published var duration: Double = 0
}

/// Wraps VLCMediaPlayer: plays the original files (MKV/AV1/VP9/FLAC/Opus/SRT) streamed from the server.
@MainActor
final class PlayerEngine: NSObject, ObservableObject {
    private(set) var vlc: VLCMediaPlayer
    private var vlcOptions: [String]
    let videoView: UIView = {
        let view = UIView()
        view.backgroundColor = .black
        return view
    }()

    @Published private(set) var current: MediaItem?
    @Published private(set) var isPlaying = false
    /// Not @Published: changes several times a second; the UI reads `clock` instead.
    private(set) var position: Double = 0
    private(set) var duration: Double = 0
    let clock = PlaybackClock()
    private var ticker: Timer?
    private var timeEvents = 0
    private var diagTask: Task<Void, Never>?
    /// Bumped when the user starts something (server load with present=true, or the Now Playing
    /// card / Play-Pause in a menu), so the UI shows the player. Auto-advance does not bump it.
    @Published private(set) var startCounter = 0
    /// iPhone: the picture area shows a cover instead of the video until the next keyframe has played, after the picture
    /// track came back mid-stream (lyrics -> video, return to the app after the background grace). See coverUntilKeyframe.
    @Published private(set) var pictureSettling = false

    weak var connection: ServerConnection?
    private var tracksApplied = false
    private var endedSent = false
    private var artwork: MPMediaItemArtwork?
    private var artworkFor: Int?
    /// Last play/pause request, to measure how long VLC takes to actually change state.
    private var pendingToggle: (at: Date, source: String, wantPlaying: Bool)?
    /// What the user asked for. Toggle decisions use this, never vlc.isPlaying: VLC reports
    /// buffering states during network playback and isPlaying is unreliable while paused.
    private var wantPlaying = false
    private var appliedSound: String
    private var audioReport = ""
    /// Loudness leveling gain (dB) of the playing track (Settings shows the total gain).
    @Published private(set) var levelGain: Float = 0
    /// What the running player's equalizer + limiter were last given (nil = unprocessed player), see applySound.
    private var appliedGain: SoundSettings.GainPlan?
    private var appliedBands: [Float] = []
    /// A value could not be set on the audio output (no var_Create): set it again once playback has started.
    private var soundRetry = false
    /// Start watchdog: VLC can sit in "stopped" without any error event (file gone on the server →
    /// HTTP 404, or a dead player instance). A load counts as started at its first time event.
    private var startedPlaying = false
    private var retriedStart = false
    private var loadGeneration = 0
    /// The picture track was left on when the app went to the background (see appDidEnterBackground).
    private var pictureKeptOn = false
    /// iPhone: the picture track stays on for `lyricsPictureGrace` s after the lyrics view opens (see setLyricsCover).
    private var lyricsKeptOn = false
    private var lyricsWatch: Task<Void, Never>?
    private var settleTask: Task<Void, Never>?
    private var backgroundWatch: Task<Void, Never>?
    private var seekWatch: Task<Void, Never>?
    /// Seek timing trace (log only, nothing acts on it): events since the seek call, see traceSeek.
    private var traceT0: Date?
    private var traceEvents: [String] = []
    private var traceTimeEvents = 0
    private var traceTask: Task<Void, Never>?
    private var startCheck: Task<Void, Never>?
    private var startTimeout: Task<Void, Never>?
    /// iOS: playback was running when a call/Siri interrupted it.
    fileprivate var resumeAfterInterruption = false
    /// The app is not in the foreground; the video track of a playing music video is switched off.
    private var inBackground = false
    private var videoHidden = false
    /// iPhone lyrics view: the lyrics replace the picture, so a video's picture track is switched off
    /// (the sound keeps playing and nothing is decoded for a picture nobody sees).
    private var lyricsCover = false
    /// Fast seek setting the current VLC input was opened with: VLC 3 reads `input-fast-seek` only when an input
    /// starts (input.c, Init), so a change made during an item is applied at its next seek (see seek(to:)).
    private var loadedFastSeek = false
    /// The current input was reopened by a seek (fast seek changed) and has not started yet; a seek made meanwhile
    /// waits in `seekAfterStart` (a jump queued before the input opens would be merged with its start-time seek).
    private var reopenedForSeek = false
    private var seekAfterStart: Double?
    /// Apple TV: the item waits for the TV to switch its frame rate before VLC starts (see DisplayMatch).
    private var awaitingDisplay = false
    /// ATV-Server (atv-audio; Apple TV, and the iPhone since 0.19.1): the sink plays this item's sound and VLC is muted.
    private var sinkActive = false
    /// A server load waits for the sink's `ready` (max 3 s) before VLC starts.
    private var sinkWaiting = false
    /// Message over the player and the menus (atv-audio lost / Sound output changed: playback paused). Stays until
    /// ⏯ / Play or Back out of the player (acknowledgeNotice).
    @Published private(set) var notice: String?
    /// The server socket is open (the sink gets the clock); false after a failure until the next socket opens.
    fileprivate var serverLinkUp = false
    /// A loss of the atv-audio target pauses with the notice once; armed again when the target is usable again.
    fileprivate var sinkLossArmed = true
    private var sinkWaitTask: Task<Void, Never>?
    private var sinkWaitStart: Double = 0
    /// Settings → Sound output → Codec: pause, switch, resume (setSinkCodec).
    fileprivate var codecTask: Task<Void, Never>?
    /// The TV's mode switch finished while waiting for the sink: VLC starts on `ready` or at the timeout.
    private var sinkStartPending = false
    /// Last item the sink reported ready, and whether it already had the current item when its load came in.
    private var sinkReadyItem: Int?
    private var sinkHadItem = false
    private var vlcMuted = false
    private var sinkTimer: Timer?
    private var positionFit = PositionFit()
    /// Last VLC time that changed, and when (ServerClock.now()); a seek waits for two samples before "playing".
    private var lastSampleTime: Double = -1
    private var lastSampleAt: Double = 0
    private var sinkSeekPending = false
    private var sentClockState = ""
    private var sentSound = ""
    /// iPhone, Sound output ATV-Server (0.19.5): the server's own player plays this queue; the app shows it and sends
    /// commands; VLC plays only a music video's picture (no sound of the iPhone's own: a muted VLC still opened a Bluetooth stream to the same
    /// headphones, which then paused one of the two; and without any sound iOS suspends the app when locked).
    private(set) var remoteActive = false
    /// Last server state's position / play state and when it arrived (the position runs on from there while playing).
    private var remoteBase: (position: Double, at: Date, playing: Bool) = (0, Date(), false)
    private var sentServerSound = ""
    /// The picture of a music video in that mode: VLC plays the video track only (`:no-audio`, no sound = no Bluetooth
    /// stream), kept on the server player's position (remoteVideoSync). nil = nothing loaded.
    private var remoteVideoID: Int?
    private var remoteVideoStarted = false
    private var remoteVideoLoadedAt = Date.distantPast
    private var remoteLastSeek = Date.distantPast
    private var remoteLastSyncLog = Date.distantPast

    /// Short id of the current VLC instance, for the logs (changes when the player is rebuilt).
    private var playerTag: String {
        String(UInt(bitPattern: ObjectIdentifier(vlc).hashValue) & 0xFFFFFF, radix: 16)
    }

    private func log(_ message: String) {
        connection?.send(["type": "log", "message": message])
    }

    /// Sound on a fresh player, before its first playback creates the audio filters: VLCKit's equalizer (it sets
    /// the chain to "equalizer"), then the fixed chain equalizer → limiter and the limiter's share of the gain.
    /// Unprocessed = no equalizer, no chain.
    private func configureAudio() {
        defer { sinkSound() }
        levelGain = SoundSettings.levelGain(for: current)
        appliedGain = nil
        appliedBands = []
        soundRetry = false
        guard let eq = SoundSettings.makeEqualizer(loudnessGain: levelGain) else {
            audioReport = "audio: \(SoundSettings.summary)"
            return
        }
        vlc.equalizer = eq
        let chain = SoundSettings.filterChain
        let result = VLCInternals.setAudioFilter(vlc, chain)
        #if os(iOS)
        watchFilterModules(chain)
        #endif
        let plan = SoundSettings.gainPlan(loudnessGain: levelGain)
        let vars = setSoundVariables(plan, bands: nil)
        appliedGain = plan
        appliedBands = SoundSettings.curve().1
        audioReport = "audio: \(SoundSettings.summary); filters '\(chain)': \(result); \(plan.logText); \(vars)"
    }

    /// Equalizer preamp (+ bands) and the limiter's makeup / threshold as variables on the running player and its
    /// audio output: the filters pick them up through their callbacks, the chain stays (VLCInternals).
    private func setSoundVariables(_ plan: SoundSettings.GainPlan, bands: [Float]?) -> String {
        var values: [(String, VLCInternals.Value)] = [
            ("equalizer-preamp", .float(plan.vlcPreamp)),
            ("compressor-makeup-gain", .float(plan.makeup)),
            ("compressor-threshold", .float(plan.threshold)),
        ]
        if let bands { values.append(("equalizer-bands", .string(SoundSettings.bandsText(bands)))) }
        let result = VLCInternals.setVariables(vlc, values)
        // Retry only for an incomplete set on the player (no var_Create); a missing audio output is fine, the next
        // one inherits the player's values. A missing symbol cannot get better.
        let n = values.count
        soundRetry = !result.hasPrefix("player \(n)/\(n)") && !result.hasPrefix("var_SetChecked not found")
            && !result.hasPrefix("player object not found")
        return "set \(result)"
    }

    /// Preset, custom curve, Boost or loudness gain changed (or the next track has another loudness gain): new
    /// values on the running player, no rebuild and no `vlc.equalizer = …` (that would restart the filters).
    /// `item`: the track the loudness gain is for. One log line per change.
    private func applySound(for item: MediaItem?, why: String) {
        defer { sinkSound() }
        guard appliedGain != nil, SoundSettings.processed else {
            levelGain = 0  // unprocessed player (processed ↔ unprocessed rebuilds, see applySettings)
            return
        }
        levelGain = SoundSettings.levelGain(for: item)
        let plan = SoundSettings.gainPlan(loudnessGain: levelGain)
        let bands = SoundSettings.curve().1
        guard plan != appliedGain || bands != appliedBands || soundRetry else { return }
        let vars = setSoundVariables(plan, bands: bands != appliedBands || soundRetry ? bands : nil)
        appliedGain = plan
        appliedBands = bands
        audioReport = "audio: \(SoundSettings.summary); \(plan.logText)"
        var track = ""
        if let item, why == "track" {
            track = String(format: " for '%@' (%@ LUFS)", item.title, item.lufs.map { String(format: "%.1f", $0) } ?? "?")
        }
        log("\(plan.logText) [\(why)]\(track); \(vars)")
        #if os(iOS)
        if why == "settings" { watchFilterRestart(why) }  // a new track restarts the filters anyway (new stream)
        #endif
    }

    /// Lines from the stream relay (StreamRelay) into the server log.
    func relayLog(_ message: String) {
        log(message)
    }

    /// UI diagnostics into the server log (e.g. full-screen events), with the app state.
    func diag(_ message: String) {
        log("\(message); \(envNote)")
    }

    /// Sound profile for the output in use (SoundProfiles): on a switch the new profile's Equalizer, Boost and
    /// Loudness go to the running player like a Settings change (a rebuild only between processed and unprocessed).
    /// `outputChanged` (Apple TV, Sound output changed on purpose): the owner's output rule on top of the profile:
    /// the TV's own sound = Equalizer Off + Boost 0, atv-audio = Equalizer on (SoundSettings.applyOutputRule).
    func updateSoundProfile(_ why: String, outputChanged: Bool = false) {
        guard let target = SoundProfiles.currentTarget() else { return }
        let from = SoundProfiles.activeName
        let switched = SoundProfiles.activate(target)
        var rule: String?
        #if os(tvOS)
        if outputChanged { rule = SoundSettings.applyOutputRule(headphones: AtvAudio.selected) }
        #endif
        guard switched || rule != nil else { return }
        log("sound profile: \(from) -> \(target.name) [\(why)]\(rule.map { " + output rule: \($0)" } ?? ""): \(SoundSettings.summary)")
        applySettings()
    }

    /// First connection of this launch: tell the server log how the previous run ended.
    func reportLaunch() {
        log("\(launchNote); \(envNote)")
    }

    func presentPlayer() {
        startCounter += 1
    }

    /// "foreground" / "background": where the app was when the previous run ended. iOS gives no exit
    /// notice, so the next launch reports it: ended in the foreground = crash (or swiped away there);
    /// in the background = killed by iOS (memory) or swiped away from the app switcher.
    private static let lastStateKey = "lastRunState"
    private var launchNote = ""

    override init() {
        launchNote = "app started; previous run ended in the \(UserDefaults.standard.string(forKey: Self.lastStateKey) ?? "unknown state")"
        UserDefaults.standard.set("foreground", forKey: Self.lastStateKey)
        SoundSettings.migrate()
        if let target = SoundProfiles.currentTarget() { SoundProfiles.activate(target) }  // before the player reads the values
        let options = PlayerSettings.vlcOptions() + SoundSettings.limiterOptions()
        vlcOptions = options
        appliedSound = SoundSettings.configKey
        vlc = Self.makePlayer(options)
        super.init()
        vlc.delegate = self
        vlc.drawable = videoView
        configureAudio()
        try? AVAudioSession.sharedInstance().setCategory(.playback, mode: .moviePlayback)
        try? AVAudioSession.sharedInstance().setActive(true)
        #if os(iOS)
        vlc.libraryInstance.loggers = [VLCLogTap.shared]
        observeAudioSession()
        #endif
        setupRemoteCommands()
        startTicker()
    }

    /// Twice a second: copy VLC's time into `clock` (local UI refresh only, nothing goes over the network).
    private func startTicker() {
        let timer = Timer(timeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        RunLoop.main.add(timer, forMode: .common)
        ticker = timer
    }

    private func tick() {
        guard current != nil else { return }
        if remoteActive {
            remoteTick()
            return
        }
        let vlcTime = Double(vlc.time.intValue) / 1000
        if vlcTime > 0 { position = vlcTime }
        if let length = vlc.media?.length, length.intValue > 0 {
            duration = Double(length.intValue) / 1000
        }
        if abs(clock.position - position) >= 0.25 { clock.position = position }
        if abs(clock.duration - duration) >= 0.5 { clock.duration = duration }
        watchProgress(vlcTime)
    }

    // MARK: - Stall watchdog

    /// VLC sometimes goes quiet while it should be playing: no time progress and no state event (seen on the iPhone:
    /// frozen at 4 s of a video, and stuck 0.1 s before the end of a video without the Ended event, so the queue
    /// never moved on). The ticker watches VLC's time while the user wants playback:
    /// - stuck within 3 s of the end for 4 s = the item is over -> report "ended" (the server plays the next one);
    /// - stuck elsewhere for 8 s = a stall -> reopen the item at the same spot once, a second stall -> report an error
    ///   (the server skips). On the internet address: 20 s, and it keeps reopening instead of skipping.
    /// Every 10 s while playing the app also sends its position, so the server and the web remote stay true.
    private var lastVLCTime: Double = -1
    private var lastProgressAt = Date()
    private var stallRetriedItem: Int?
    private var lastHeartbeat = Date()

    private func watchProgress(_ vlcTime: Double) {
        let now = Date()
        if vlcTime != lastVLCTime {
            lastVLCTime = vlcTime
            lastProgressAt = now
        }
        guard let item = current, wantPlaying, startedPlaying, !endedSent else {
            lastProgressAt = now  // the clock only runs while playback is wanted
            return
        }
        if now.timeIntervalSince(lastHeartbeat) >= 10 {
            lastHeartbeat = now
            report()
        }
        let stuck = now.timeIntervalSince(lastProgressAt)
        let nearEnd = duration > 0 && vlcTime >= duration - 3
        let state = VLCMediaPlayerStateToString(vlc.state)
        if nearEnd && stuck >= 4 {
            log("end not signalled by VLC: '\(item.title)' stuck at \(String(format: "%.1f", vlcTime)) of \(Int(duration)) s for \(Int(stuck)) s, state \(state) -> next; \(envNote)")
            finish()
        } else if !nearEnd && stuck >= (Config.isRemote ? 20 : 8) {
            lastProgressAt = now
            if stallRetriedItem != item.id || Config.isRemote {  // internet address: keep trying, never skip
                stallRetriedItem = item.id
                log("stall: '\(item.title)' stuck at \(String(format: "%.1f", vlcTime)) s for \(Int(stuck)) s, state \(state), video hidden \(videoHidden) -> reopening at that spot; \(mediaNote)")
                load(item, position: max(0, vlcTime - 1), autoplay: true, present: false, force: true)
            } else {
                log("stall again: '\(item.title)' stuck at \(String(format: "%.1f", vlcTime)) s, state \(state) -> skipping; \(mediaNote)")
                wantPlaying = false  // the server answers the error with the next item (autoplay)
                setPlaying(false)
                connection?.send(["type": "error", "item": item.id, "message": "playback stalled twice"])
            }
        }
    }

    /// One log line per item, 6 s after it starts: shows whether VLC time events arrive and time advances.
    private func scheduleDiagnostics(for item: MediaItem) {
        diagTask?.cancel()
        timeEvents = 0
        let startTime = vlc.time.intValue
        diagTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            guard let self, !Task.isCancelled, self.current?.id == item.id else { return }
            self.connection?.send([
                "type": "log",
                "message": "\(self.audioReport); progress check '\(item.title)': timeEvents=\(self.timeEvents) vlcTime \(startTime)->\(self.vlc.time.intValue) ms clock=\(Int(self.clock.position)) s state=\(VLCMediaPlayerStateToString(self.vlc.state)) playing=\(self.isPlaying); audio blocks decoded \(self.vlc.media?.numberOfDecodedAudioBlocks ?? -1), buffers lost \(self.vlc.media?.numberOfLostAudioBuffers ?? -1); \(self.mediaNote)",
            ])
            if item.isVideo && !self.videoHidden {
                self.logPictureStats(after: 10, label: "at 6-16 s of '\(item.title)'")
            }
        }
    }

    private static func makePlayer(_ options: [String]) -> VLCMediaPlayer {
        options.isEmpty ? VLCMediaPlayer() : VLCMediaPlayer(options: options)
    }

    // MARK: - Commands from the server

    /// Settings: audio only / audio + video over the remote link changed, or the link switched between home
    /// and remote: reopen what is loaded, same position.
    func streamChanged() {
        guard let item = current else { return }
        load(item, position: position, autoplay: wantPlaying, present: false, force: true)
    }

    /// A newer copy of the loaded item (the queue state after a rescan linked other versions, or a ♥ changed): take its
    /// version links and heart without reloading, so the chips and the quick panel's Version / Love rows are current.
    func refreshLinks(_ item: MediaItem) {
        guard var loaded = current, loaded.id == item.id,
              loaded.versions != item.versions || loaded.videos != item.videos || loaded.loved != item.loved else { return }
        loaded.versions = item.versions
        loaded.videos = item.videos
        loaded.loved = item.loved
        current = loaded
        #if os(iOS)
        syncSystemControls()
        #endif
    }

    /// `fromServer`: a load message (the atv-audio sink got the same one); the app's own reopens pass false.
    func load(_ item: MediaItem, position startAt: Double, autoplay: Bool, present: Bool = false,
              retry: Bool = false, force: Bool = false, fromServer: Bool = false) {
        if !autoplay, !force, current?.id == item.id, vlc.media != nil {
            return  // resume sync after a reconnect: keep whatever is playing now
        }
        if remoteActive {  // the server's player plays it (a load from before server_play reached the server)
            log("load '\(item.title)' id \(item.id) not played here: the server's player plays this queue")
            return
        }
        current = item
        #if os(iOS)
        syncSystemControls()
        #endif
        applySound(for: item, why: "track")
        videoHidden = false  // new media starts with its picture track on
        traceTask?.cancel()
        traceT0 = nil
        pictureKeptOn = false
        backgroundWatch?.cancel()
        seekWatch?.cancel()
        lyricsKeptOn = false
        lyricsWatch?.cancel()
        settleTask?.cancel()
        pictureSettling = false
        if item.isVideo { KeyframeStore.shared.prefetch(item) }
        tracksApplied = false
        endedSent = false
        isPlaying = false  // the next VLC event reports the real state for the new item
        pendingToggle = nil
        wantPlaying = autoplay
        startedPlaying = false
        reopenedForSeek = false
        seekAfterStart = nil
        if !retry { retriedStart = false }
        loadGeneration += 1
        startCheck?.cancel()
        startTimeout?.cancel()
        duration = item.duration ?? 0
        position = startAt
        var streamURL = item.mediaURL
        #if os(iOS)
        if Config.isRemote, item.localPath == nil, let login = Config.credentials,
           let relayed = StreamRelay.shared.url(for: streamURL, itemID: item.id, login: login) {
            streamURL = relayed
        } else {
            StreamRelay.shared.release()
        }
        #endif
        let media = VLCMedia(url: streamURL)
        media.addOption(Config.isRemote ? ":network-caching=3000" : ":network-caching=1500")
        if item.localPath != nil, item.mediaURL.scheme == "smb" {
            for option in LocalSettings.smbOptions { media.addOption(option) }  // login for the share (never logged)
        }
        loadedFastSeek = PlayerSettings.fastSeek
        if loadedFastSeek {
            // Seek to the nearest keyframe instead of decoding up to it (AV1 keyframes are 2-7 s apart).
            media.addOption(":input-fast-seek")
        }
        if startAt > 1 {
            media.addOption(":start-time=\(Int(startAt))")
        }
        vlc.media = media
        log("load '\(item.title)' id \(item.id) at \(Int(startAt)) s autoplay=\(autoplay) present=\(present)\(retry ? " RETRY" : "") player \(playerTag)")
        #if os(tvOS)
        beginSinkItem(item, autoplay: autoplay, fromServer: fromServer)
        // The TV switches its mode first (Match frame rate); the start timeout counts from the real start.
        awaitingDisplay = true
        let generation = loadGeneration
        // In the background no mode is asked (system mode there); appDidBecomeActive asks on return.
        DisplayMatch.prepare(for: item, allowed: !inBackground, log: { [weak self] in self?.log($0) }) { [weak self] in
            guard let self, generation == self.loadGeneration else { return }
            self.awaitingDisplay = false
            if autoplay { self.startAfterDisplay(item) }
            self.scheduleDiagnostics(for: item)  // counts from the real start, not from before the wait
        }
        #else
        beginSinkItem(item, autoplay: autoplay, fromServer: fromServer)
        if autoplay {
            if sinkWaiting {
                sinkStartPending = true  // sinkReady or the 3 s timeout starts VLC (endSinkWait)
            } else {
                vlc.play()
                armStartTimeout(for: item)
            }
        }
        scheduleDiagnostics(for: item)
        #endif
        if autoplay, present { startCounter += 1 }
        clock.position = startAt
        clock.duration = duration
        fetchArtwork(for: item)
        updateNowPlaying()
    }

    #if os(tvOS)
    /// Deferred start of a load once the TV has its mode; not if the user paused meanwhile.
    private func startAfterDisplay(_ item: MediaItem) {
        guard wantPlaying else {
            log("display: '\(item.title)' not started (paused or stopped while the TV switched)")
            return
        }
        if sinkWaiting {
            sinkStartPending = true  // sinkReady or the timeout starts VLC
            return
        }
        vlc.play()
        armStartTimeout(for: item)
    }

    /// Settings: "Match frame rate" was turned off.
    func matchFrameRateTurnedOff() {
        DisplayMatch.reset("switch turned off") { [weak self] in self?.log($0) }
    }
    #endif

    /// Nothing loaded any more (switching between server and no-server mode).
    func unload() {
        loadGeneration += 1  // cancels the start / seek watchdogs of the old item
        awaitingDisplay = false
        #if os(tvOS)
        DisplayMatch.reset("unload") { [weak self] in self?.log($0) }
        #endif
        setSinkActive(false, log: sinkActive ? "atv-audio: off (unload)" : nil)
        remoteActive = false
        remoteVideoID = nil
        pictureSettling = false
        sinkWaitTask?.cancel()
        sinkWaiting = false
        sinkStartPending = false
        startCheck?.cancel()
        startTimeout?.cancel()
        diagTask?.cancel()
        seekWatch?.cancel()
        traceTask?.cancel()
        wantPlaying = false
        pendingToggle = nil
        vlc.stop()
        current = nil
        levelGain = 0  // Settings' "Total now" without a track
        setPlaying(false)
        position = 0
        duration = 0
        clock.position = 0
        clock.duration = 0
        artwork = nil
        artworkFor = nil
        updateNowPlaying()
    }

    /// 15 s (internet address: 30 s) without a single time event while the user wants playback = the start failed.
    private func armStartTimeout(for item: MediaItem) {
        let generation = loadGeneration
        let seconds: UInt64 = Config.isRemote ? 30 : 15
        startTimeout = Task { [weak self] in
            try? await Task.sleep(nanoseconds: seconds * 1_000_000_000)
            guard let self, !Task.isCancelled, generation == self.loadGeneration,
                  self.wantPlaying, !self.startedPlaying else { return }
            self.startFailed(item, "no playback after \(seconds) s, state \(VLCMediaPlayerStateToString(self.vlc.state))")
        }
    }

    /// VLC reported stopped/error before the item ever played. Re-check 1.5 s later (VLC also emits
    /// a stop for the previous media when a new one is set), then treat it as a failed start.
    private func checkStartSoon() {
        // A load waiting for the TV's mode switch is stopped on purpose (VLC posts Stopped for the previous media).
        guard wantPlaying, !startedPlaying, !awaitingDisplay, !sinkWaiting, let item = current else { return }
        let generation = loadGeneration
        startCheck?.cancel()
        startCheck = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            guard let self, !Task.isCancelled, generation == self.loadGeneration,
                  self.wantPlaying, !self.startedPlaying, !self.awaitingDisplay, !self.sinkWaiting else { return }
            let state = self.vlc.state
            guard state == .stopped || state == .error || state == .ended else { return }
            self.startFailed(item, "VLC \(VLCMediaPlayerStateToString(state)) before playback started")
        }
    }

    /// First failure: new VLC instance and one retry. Second: report it, the server skips to the next item
    /// (internet address: retry again, never skip).
    private func startFailed(_ item: MediaItem, _ reason: String) {
        guard current?.id == item.id else { return }
        startCheck?.cancel()
        startTimeout?.cancel()
        if !retriedStart || Config.isRemote {  // internet address: keep trying, never skip
            retriedStart = true
            log("start failed '\(item.title)': \(reason); player \(playerTag) -> rebuilding VLC and retrying")
            #if os(iOS)
            if StreamRelay.shared.inUse {
                // A dead relay port fails every start at once: check it (new listener if needed) before the retry.
                let generation = loadGeneration
                StreamRelay.shared.verify("start failed") { [weak self] _ in
                    Task { @MainActor in
                        guard let self, generation == self.loadGeneration, self.current?.id == item.id,
                              self.wantPlaying else { return }
                        self.retryStart(item)
                    }
                }
                return
            }
            #endif
            retryStart(item)
        } else {
            log("start failed again '\(item.title)': \(reason); player \(playerTag) -> skipping")
            wantPlaying = false
            setPlaying(false)
            updateNowPlaying()
            connection?.send(["type": "error", "item": item.id, "message": "VLC could not start the file: \(reason)"])
        }
    }

    private func retryStart(_ item: MediaItem) {
        rebuildPlayer("start failed")
        load(item, position: position, autoplay: true, present: false, retry: true)
    }

    func control(_ action: String, position target: Double?) {
        switch action {
        case "play": play(source: "remote")
        case "pause": pause(source: "remote")
        case "toggle": togglePlay(source: "remote")
        case "seek": seek(to: target ?? 0)
        case "stop":
            wantPlaying = false
            vlc.stop()
            setPlaying(false)
            updateNowPlaying()
            sinkClock(force: true)
            #if os(tvOS)
            DisplayMatch.reset("stop") { [weak self] in self?.log($0) }
            #endif
        default: break
        }
    }

    // MARK: - Local controls (Siri Remote / Control Center)

    /// Menus have nested Play/Pause handlers (ContentView's NavigationStack and SettingsView); if
    /// tvOS delivers one press to both, the second toggle would undo the first.
    private var lastMenuToggle = Date.distantPast

    func togglePlay(source: String) {
        if source == "menu" {
            guard Date().timeIntervalSince(lastMenuToggle) > 0.3 else { return }
            lastMenuToggle = Date()
        }
        if remoteActive {
            remoteCommand(isPlaying ? "pause" : "play", source: source)
            return
        }
        if wantPlaying {
            pause(source: source)
        } else {
            play(source: source)
        }
    }

    func play(source: String) {
        if remoteActive {
            remoteCommand("play", source: source)
            return
        }
        #if os(iOS)
        updateSoundProfile("play")  // a route change while the app was suspended may not have been delivered
        #endif
        // ⏯ / Play acknowledges the atv-audio notice and then plays normally (without sound if the sink is still
        // missing); a first Play while it is missing shows the notice instead.
        if !acknowledgeNotice("play"), sinkHoldsPlay() { return }
        logRequest("play", source)
        wantPlaying = true
        pendingToggle = (Date(), source, true)
        #if os(iOS)
        vlcLogWindow("play via \(source)")
        #endif
        switch vlc.state {
        case .stopped, .ended, .error:
            // The stream was closed (long pause, network drop): reopen at the same position.
            if let item = current {
                load(item, position: position, autoplay: true, present: false)
            }
        default:
            traceSeek(to: Double(vlc.time.intValue) / 1000, label: "resume")
            vlc.play()
            sinkRestartFit(afterSeek: false)
        }
    }

    func pause(source: String) {
        if remoteActive {
            remoteCommand("pause", source: source)
            return
        }
        logRequest("pause", source)
        wantPlaying = false
        pendingToggle = (Date(), source, false)
        #if os(iOS)
        vlcLogWindow("pause via \(source)")
        #endif
        if vlc.canPause {
            vlc.pause()
        } else {
            vlc.stop()
        }
        sinkClock(force: true)
    }

    private func logRequest(_ action: String, _ source: String) {
        connection?.send([
            "type": "log",
            "message": "\(action) requested via \(source): vlc state \(VLCMediaPlayerStateToString(vlc.state)), wantPlaying \(wantPlaying); \(envNote)",
        ])
    }

    /// Where the app is and how much memory it may still use: tells a system pause (lock screen, headset,
    /// background video) from a user press, and a memory kill from a crash, in the server log.
    private var envNote: String {
        let state: String
        switch UIApplication.shared.applicationState {
        case .active: state = "active"
        case .inactive: state = "inactive"
        default: state = "background"
        }
        let route = AVAudioSession.sharedInstance().currentRoute.outputs.map { $0.portType.rawValue }.joined(separator: "+")
        return "app \(state), output \(route.isEmpty ? "none" : route), sound profile \(SoundProfiles.activeName), free memory \(os_proc_available_memory() / 1_048_576) MB"
    }

    /// What VLC currently has: picture, tracks. Logged with the 6 s progress check of every item.
    private var mediaNote: String {
        let video = current?.isVideo == true
            ? "video out \(vlc.hasVideoOut) size \(Int(vlc.videoSize.width))x\(Int(vlc.videoSize.height)) track \(vlc.currentVideoTrackIndex)"
            : "audio only"
        return "\(video), audio track \(vlc.currentAudioTrackIndex) of \(vlc.numberOfAudioTracks), \(envNote)"
    }

    /// Position/length straight from VLC, for the info bar's own refresh.
    var livePosition: Double {
        if remoteActive { return remotePosition }
        let t = Double(vlc.time.intValue) / 1000
        return t > 0 ? t : position
    }

    var liveDuration: Double {
        if remoteActive { return duration }
        if let length = vlc.media?.length, length.intValue > 0 {
            return Double(length.intValue) / 1000
        }
        return duration
    }

    func seek(to seconds: Double) {
        let target = max(0, seconds)
        if remoteActive {
            log("seek to \(Int(target)) s -> the server's player")
            connection?.command("seek", ["position": target])
            remoteBase = (target, Date(), remoteBase.playing)
            remoteLastSeek = .distantPast  // the picture follows at once
            remoteTick()
            return
        }
        if reopenedForSeek || awaitingDisplay || sinkWaiting, !startedPlaying {
            // VLC ignores a jump before its input is open (fast-seek reopen, waiting for the TV's mode switch or the
            // atv-audio sink).
            log("seek to \(Int(target)) s: input not open yet (\(awaitingDisplay ? "TV switching mode" : sinkWaiting ? "waiting for atv-audio" : "fast-seek reopen")), jumping once it starts")
            seekAfterStart = target
            position = target
            clock.position = target
            sinkRestartFit(afterSeek: true)
            report()
            updateNowPlaying()
            return
        }
        if wantPlaying, let item = current, vlc.media != nil, PlayerSettings.fastSeek != loadedFastSeek {
            // Fast seek was switched during this item: reopen it at the target so the jump uses the new setting
            // (one reload, at a moment that already has a seek gap; later seeks are plain seeks again). Paused: plain
            // seek, the setting applies at the next load (a reopen without play would drop the paused picture).
            log("seek to \(Int(target)) s: fast seek now \(PlayerSettings.fastSeek ? "on" : "off"), reopening '\(item.title)' at the target")
            load(item, position: target, autoplay: true, present: false, force: true)
            reopenedForSeek = true
            report()
            updateNowPlaying()
            return
        }
        log("seek to \(Int(target)) s requested: seekable \(vlc.isSeekable), state \(VLCMediaPlayerStateToString(vlc.state))")
        watchSeek(to: target)
        traceSeek(to: target)
        endPictureCover(reason: "seek")
        #if os(iOS)
        vlcLogWindow(String(format: "seek to %.1f s", target))
        #endif
        vlc.time = VLCTime(int: Int32(target * 1000))
        position = target
        clock.position = target
        sinkRestartFit(afterSeek: true)
        report()
        updateNowPlaying()
    }

    /// Diagnostic only (nothing acts on it): where a seek lands and what it costs. Logged: the position before the jump, the
    /// target, where VLC's clock is 0.3 s after the jump (with fast seek on VLC lands on the keyframe BEFORE the target:
    /// target - landed = how far early), and 3 s later how much playback time passed against the wall clock (the difference =
    /// how long it stood still) plus audio blocks decoded / buffers lost meanwhile. A new seek or load cancels the watch (a
    /// burst of seeks reports the last one).
    private func watchSeek(to target: Double) {
        seekWatch?.cancel()
        guard wantPlaying, current != nil else { return }
        let generation = loadGeneration
        let id = current?.id
        let from = Double(vlc.time.intValue) / 1000
        let fast = PlayerSettings.fastSeek
        seekWatch = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 300_000_000)
            guard let self, !Task.isCancelled, generation == self.loadGeneration else { return }
            let w0 = Date(), t0 = Double(self.vlc.time.intValue) / 1000
            let decoded0 = self.vlc.media?.numberOfDecodedAudioBlocks ?? 0
            let lost0 = self.vlc.media?.numberOfLostAudioBuffers ?? 0
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard !Task.isCancelled, generation == self.loadGeneration, self.current?.id == id, self.wantPlaying else { return }
            let wall = Date().timeIntervalSince(w0), t1 = Double(self.vlc.time.intValue) / 1000
            let stalled = max(0, wall - (t1 - t0))
            let decoded = (self.vlc.media?.numberOfDecodedAudioBlocks ?? 0) - decoded0
            let lost = (self.vlc.media?.numberOfLostAudioBuffers ?? 0) - lost0
            func f(_ x: Double) -> String { String(format: "%.1f", x) }
            self.log("seek diag: from \(f(from)) s to target \(f(target)) s, fast seek \(fast ? "on" : "off"); clock 0.3 s later \(f(t0)) s (\(f(target - t0)) s before target), \(f(wall)) s later \(f(t1)) s: playback advanced \(f(t1 - t0)) s (stood still ~\(f(stalled)) s), audio blocks +\(decoded), buffers lost +\(lost), video \(self.videoHidden ? "off" : "on"); \(self.envNote)")
        }
    }

    private func traceNote(_ text: String) {
        guard let t0 = traceT0, traceEvents.count < 30 else { return }
        traceEvents.append("\(text)@\(Int(Date().timeIntervalSince(t0) * 1000))")
    }

    /// Diagnostic only: WHERE the time goes after a seek. The seek diag above starts 0.3 s late and reads VLC's clock,
    /// which already shows the target right after the call, so it cannot see an audio break. This one starts at the seek
    /// call and samples every 50 ms for 4 s: VLC's clock, the audio buffers actually handed to the audio output
    /// (`playedAudioBuffers`), and bytes read from the input; plus the VLC state changes and the first time events with
    /// their ms offsets. One log line per seek (a new seek or load cancels the previous trace).
    private func traceSeek(to target: Double, label: String = "seek") {
        traceTask?.cancel()
        guard wantPlaying, current != nil, vlc.media != nil else { return }
        let t0 = Date()
        traceT0 = t0
        traceEvents = []
        traceTimeEvents = 0
        let generation = loadGeneration
        let id = current?.id
        let from = Double(vlc.time.intValue) / 1000
        let fast = PlayerSettings.fastSeek
        let video = videoHidden ? "off" : "on"
        let latency = AVAudioSession.sharedInstance().outputLatency
        traceTask = Task { [weak self] in
            var samples: [(ms: Int, clock: Int, played: Int, read: Int)] = []
            while !Task.isCancelled {
                guard let self, generation == self.loadGeneration, self.current?.id == id else { return }
                let ms = Int(Date().timeIntervalSince(t0) * 1000)
                if ms > 4000 { break }
                let st = self.vlc.media?.statistics
                samples.append((ms, Int(self.vlc.time.intValue), Int(st?.playedAudioBuffers ?? 0), Int(st?.readBytes ?? 0)))
                try? await Task.sleep(nanoseconds: 50_000_000)
            }
            guard let self, !Task.isCancelled, generation == self.loadGeneration, samples.count > 4 else { return }
            // longest stretch in which no audio buffer reached the audio output
            var lastChange = samples[0].ms
            var maxGap = 0, gapStart = 0
            var firstIncrease = -1
            for i in 1..<samples.count {
                if samples[i].played != samples[i - 1].played {
                    if firstIncrease < 0 { firstIncrease = samples[i].ms }
                    let gap = samples[i].ms - lastChange
                    if gap > maxGap { maxGap = gap; gapStart = lastChange }
                    lastChange = samples[i].ms
                }
            }
            let tail = samples[samples.count - 1].ms - lastChange
            if tail > maxGap { maxGap = tail; gapStart = lastChange }
            func at(_ ms: Int) -> (clock: Int, played: Int, read: Int) {
                let s = samples.last(where: { $0.ms <= ms }) ?? samples[0]
                return (s.clock, s.played, s.read)
            }
            let base = at(0)
            let marks = [0, 500, 1000, 1500, 2000, 2500, 3000, 3500]
            let clockTxt = marks.map { String(format: "%.1f", Double(at($0).clock) / 1000 - target) }.joined(separator: " ")
            let playedTxt = zip(marks, marks.dropFirst()).map { String(at($1).played - at($0).played) }.joined(separator: " ")
            let readAll = Double(samples[samples.count - 1].read - base.read) / 1e6
            let read1 = Double(at(1000).read - base.read) / 1e6
            func f(_ x: Double) -> String { String(format: "%.1f", x) }
            self.log("\(label) trace: from \(f(from)) s to \(f(target)) s, fast seek \(fast ? "on" : "off"), video \(video), output latency \(Int(latency * 1000)) ms | events [\(self.traceEvents.joined(separator: ", "))], \(self.traceTimeEvents) time events | audio buffers played: first increase at \(firstIncrease) ms, longest silent stretch \(maxGap) ms starting at \(gapStart) ms | clock minus target every 0.5 s [\(clockTxt)] | buffers played per 0.5 s [\(playedTxt)] | input read +\(f(readAll)) MB (first second +\(f(read1)) MB); \(self.envNote)")
            self.traceT0 = nil
        }
    }

    func seek(by delta: Double) {
        let upper = duration > 1 ? duration - 1 : position + max(delta, 0)
        seek(to: min(max(0, position + delta), upper))
    }

    func next() {
        connection?.command("next")
    }

    func previous() {
        connection?.command("prev", ["position": position])
    }

    /// How long the iPhone keeps a music video's picture track on after the app is left (fixed, no setting).
    private static let backgroundPictureGrace: TimeInterval = 60

    /// Leaving the app (Home button / lock): music keeps playing unless disabled in Settings; a music video
    /// keeps playing as audio only if its Settings switch is on, else it pauses. With the picture track switched off
    /// (tvOS never gets here) it needs a decoder restart on return, which waits for the next keyframe (1.6-7 s in this
    /// library) = the picture glitches for a few seconds. So on the iPhone the track stays ON for the first
    /// `backgroundPictureGrace` seconds: VLC's iOS video output skips drawing while the app is in the background
    /// (makeCurrent fails, the picture is released) and the decoder keeps running unseen, so a quick app switch finds
    /// the picture current. After that the track is switched off, so a long stretch (locked screen) costs no decoding;
    /// returning then restarts the picture as before. A video that LOADS while in the background still starts with
    /// the track off (the vout cannot be created then, see applyTracks).
    func appDidEnterBackground() {
        #if os(tvOS)
        defer { DisplayMatch.reset("background") { [weak self] in self?.log($0) } }  // after a video is paused
        #endif
        inBackground = true
        UserDefaults.standard.set("background", forKey: Self.lastStateKey)
        if remoteActive {  // nobody sees the picture: stop it (the sound plays on the server)
            stopRemoteVideo("background")
            return
        }
        #if os(iOS)
        if lyricsKeptOn {  // lyrics view + app left: nobody will see the picture soon, stop decoding it
            lyricsKeptOn = false
            lyricsWatch?.cancel()
            hideVideo()
        }
        #endif
        guard wantPlaying else { return }
        if current?.isVideo == true {
            if PlayerSettings.keepVideoAudioInBackground {
                #if os(iOS)
                if !lyricsCover, !videoHidden {
                    pictureKeptOn = true
                    log("background: picture track kept on for \(Int(Self.backgroundPictureGrace)) s (VLC drops the frames itself), watching the clock; \(envNote)")
                    watchBackgroundPicture()
                    return
                }
                #endif
                hideVideo()
            } else {
                pause(source: "background")
            }
        } else if !PlayerSettings.keepMusicInBackground {
            pause(source: "background")
        }
    }

    /// Back in the app: bring the picture back.
    func appDidBecomeActive() {
        inBackground = false
        backgroundWatch?.cancel()
        UserDefaults.standard.set("foreground", forKey: Self.lastStateKey)
        if pictureKeptOn {
            pictureKeptOn = false
            if !videoHidden {
                log("foreground: picture track was kept on in the background, nothing to restart; \(envNote)")
                logPictureStats(after: 3, label: "3 s after returning with the picture kept on")
            }
        }
        if !lyricsCover { showVideo() }
        #if os(tvOS)
        // The mode was reset in the background: ask for the current video's rate again (no deferred start), but only
        // while it is still open in VLC (a stopped / ended item asks again when play() reopens it).
        if let item = current, item.isVideo, !awaitingDisplay, ![VLCMediaPlayerState.stopped, .ended, .error].contains(vlc.state) {
            DisplayMatch.prepare(for: item, allowed: true, log: { [weak self] in self?.log($0) }) {}
        }
        #endif
    }

    #if os(iOS)
    /// Ends the "picture kept on" state in the background: after `backgroundPictureGrace` seconds, and at once (safety net)
    /// if the VLC clock stands still for 3 s while playback is wanted, so the sound never depends on this.
    private func watchBackgroundPicture() {
        backgroundWatch?.cancel()
        let generation = loadGeneration
        let started = Date()
        backgroundWatch = Task { [weak self] in
            var last: Int32 = -1
            var since = Date()
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 500_000_000)
                guard let self, generation == self.loadGeneration, self.inBackground, self.pictureKeptOn,
                      !self.videoHidden, self.wantPlaying else { return }
                if Date().timeIntervalSince(started) >= Self.backgroundPictureGrace {
                    self.log("background: \(Int(Self.backgroundPictureGrace)) s are up -> picture track off (decoding stops); \(self.envNote)")
                    self.pictureKeptOn = false
                    self.hideVideo()
                    return
                }
                let now = self.vlc.time.intValue
                if now != last {
                    last = now
                    since = Date()
                } else if Date().timeIntervalSince(since) >= 3 {
                    self.log("background: VLC clock frozen at \(now / 1000) s for 3 s with the picture kept on, state \(VLCMediaPlayerStateToString(self.vlc.state)) -> picture track off; \(self.envNote)")
                    self.pictureKeptOn = false
                    self.hideVideo()
                    return
                }
            }
        }
    }
    #endif

    /// How long the iPhone keeps decoding a music video's picture unseen after the lyrics view opens (fixed, no setting).
    private static let lyricsPictureGrace: TimeInterval = 60

    /// Apple TV: the lyrics screen is drawn over the video and the picture track is never switched off for it (mains
    /// power, so unseen decoding costs nothing that matters), so switching back never waits for a keyframe.
    #if os(tvOS)
    private static let pictureStaysOnUnderLyrics = true
    #else
    private static let pictureStaysOnUnderLyrics = false
    #endif

    /// The lyrics view is on screen instead of the picture (or not any more). iPhone: the picture track stays on for the
    /// first `lyricsPictureGrace` seconds, so switching back to the video within that time shows a clean picture at once
    /// (a track switched on mid-stream is blocky until the next keyframe); after that it is switched off (no unseen
    /// decoding while the lyrics stay up) and the return is covered until the next keyframe (coverUntilKeyframe).
    func setLyricsCover(_ on: Bool) {
        guard on != lyricsCover else { return }
        lyricsCover = on
        if remoteActive {
            if on { stopRemoteVideo("lyrics view") } else { remoteVideoSync() }
            return
        }
        guard current?.isVideo == true else { return }
        if Self.pictureStaysOnUnderLyrics {
            if on {
                log("lyrics view: picture track stays on under the lyrics (Apple TV), switching back is instant; \(envNote)")
            } else if videoHidden {
                if !(inBackground && PlayerSettings.keepVideoAudioInBackground) { showVideo() }
            } else {
                log("lyrics view closed: the picture track stayed on, nothing to restart; \(envNote)")
            }
            return
        }
        if on {
            #if os(iOS)
            if !videoHidden {
                endPictureCover(reason: "lyrics view")
                lyricsKeptOn = true
                log("lyrics view: picture track kept on for \(Int(Self.lyricsPictureGrace)) s, switching back within that time is instant; \(envNote)")
                watchLyricsPicture()
                return
            }
            #endif
            hideVideo()
        } else {
            #if os(iOS)
            lyricsWatch?.cancel()
            if lyricsKeptOn {
                lyricsKeptOn = false
                if !videoHidden {
                    log("lyrics view closed within \(Int(Self.lyricsPictureGrace)) s: the picture track was kept on, nothing to restart; \(envNote)")
                    return
                }
            }
            #endif
            if !(inBackground && PlayerSettings.keepVideoAudioInBackground) {
                showVideo()
            }
        }
    }

    #if os(iOS)
    private func watchLyricsPicture() {
        lyricsWatch?.cancel()
        let generation = loadGeneration
        lyricsWatch = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(Self.lyricsPictureGrace * 1_000_000_000))
            guard let self, !Task.isCancelled, generation == self.loadGeneration, self.lyricsKeptOn,
                  self.lyricsCover, !self.videoHidden else { return }
            self.lyricsKeptOn = false
            self.log("lyrics view: \(Int(Self.lyricsPictureGrace)) s are up -> picture track off (decoding stops); \(self.envNote)")
            self.hideVideo()
        }
    }
    #endif

    /// The picture track just came back mid-stream: the decoder has no reference picture until the next keyframe and the
    /// picture is blocky meanwhile. Cover it (the views show the artwork) until playback has passed that keyframe, using
    /// the keyframe times from the server; unknown times = 2.5 s; never longer than 8 s of playback.
    private func coverUntilKeyframe() {
        guard let item = current, item.isVideo else { return }
        settleTask?.cancel()
        let now = Double(vlc.time.intValue) / 1000
        let next = KeyframeStore.shared.next(after: now + 0.05, for: item.id)
        let until: Double
        let why: String
        if let next {
            until = min(next + 0.25, now + 8)
            why = next.isFinite ? String(format: "next keyframe at %.1f s", next) : "no keyframe left in the file"
        } else {
            until = now + 2.5
            why = "keyframe times unknown"
        }
        pictureSettling = true
        let started = Date()
        log(String(format: "picture cover on at %.1f s until %.1f s (%@); ", now, until, why) + envNote)
        let generation = loadGeneration
        settleTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 100_000_000)
                guard let self, generation == self.loadGeneration, self.pictureSettling, !self.videoHidden else { return }
                if Double(self.vlc.time.intValue) / 1000 >= until { break }
            }
            guard let self, !Task.isCancelled, generation == self.loadGeneration, self.pictureSettling else { return }
            self.pictureSettling = false
            self.log(String(format: "picture cover off at %.1f s after %.1f s", Double(self.vlc.time.intValue) / 1000,
                            Date().timeIntervalSince(started)))
        }
    }

    private func endPictureCover(reason: String) {
        settleTask?.cancel()
        guard pictureSettling else { return }
        pictureSettling = false
        log("picture cover off (\(reason))")
    }

    private func hideVideo() {
        guard !videoHidden, !remoteActive else { return }  // remote: the picture-only player is stopped instead
        videoHidden = true
        endPictureCover(reason: "picture track off")
        vlc.currentVideoTrackIndex = -1
        #if os(iOS)
        updateNowPlaying()
        #endif
        log("video track off (\(lyricsCover ? "lyrics view" : "background")), audio keeps playing; \(envNote)")
    }

    private func showVideo() {
        guard videoHidden, !remoteActive else { return }
        videoHidden = false
        if let track = trackIDs(vlc.videoTrackIndexes).first {
            vlc.currentVideoTrackIndex = track
        }
        #if os(iOS)
        updateNowPlaying()
        #endif
        log("foreground: video track back on; \(envNote)")
        checkPictureAfterSwitch()
        coverUntilKeyframe()
    }

    /// Turning the picture track on mid-stream can start the decoder off a keyframe. Fixes tried so far made it worse:
    /// v0.18.2 seeked to the current spot (a ~1 s gap plus a jump back with fast seek) and v0.18.5 reopened the item
    /// when the VLC picture counters said "choppy", but those counters read 0 right after the switch (and garbage after
    /// a reload), so it reopened on EVERY switch. Now the switch touches nothing; the counters are only logged.
    private func checkPictureAfterSwitch() {
        logPictureStats(after: 3, label: "3 s after the picture came back (log only, nothing is restarted)")
    }

    /// Displayed vs lost pictures over the next `seconds` (VLC media statistics): a choppy video shows lost pictures.
    func logPictureStats(after seconds: Double, label: String) {
        guard let media = vlc.media else { return }
        let shown0 = media.numberOfDisplayedPictures, lost0 = media.numberOfLostPictures
        let id = current?.id
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { [weak self] in
            guard let self, self.current?.id == id, let m = self.vlc.media else { return }
            let shown = m.numberOfDisplayedPictures - shown0, lost = m.numberOfLostPictures - lost0
            self.log("pictures \(label): \(shown) shown, \(lost) lost in \(Int(seconds)) s; \(self.envNote)")
        }
    }

    /// Re-read Settings. Subtitle style options need a new VLC instance; playback resumes at the same position.
    func applySettings() {
        SoundSettings.noteInUse()  // the preset the output rule turns back on
        if remoteActive {  // no player here: the sound settings go to the server's player, the rest waits for the next load
            levelGain = SoundSettings.levelGain(for: current)
            sendServerSound()
            return
        }
        let options = PlayerSettings.vlcOptions() + SoundSettings.limiterOptions()
        let sound = SoundSettings.configKey
        guard options != vlcOptions || sound != appliedSound else {
            applySound(for: current, why: "settings")
            tracksApplied = false
            applyTracks()
            return
        }
        vlcOptions = options
        appliedSound = sound
        let item = current
        let resumeAt = position
        let wasPlaying = wantPlaying
        rebuildPlayer("settings")
        if let item {
            load(item, position: resumeAt, autoplay: wasPlaying, present: false)
        }
    }

    /// Fresh VLC instance with the current options (subtitle style; sound processed or not).
    private func rebuildPlayer(_ why: String) {
        vlc.delegate = nil
        vlc.stop()
        vlc = Self.makePlayer(vlcOptions)
        videoHidden = false
        vlcMuted = false  // a new instance starts with its sound on; the next load mutes it again for atv-audio
        vlc.delegate = self
        vlc.drawable = videoView
        configureAudio()
        #if os(iOS)
        vlc.libraryInstance.loggers = [VLCLogTap.shared]
        #endif
        log("player rebuilt (\(why)): player \(playerTag); \(audioReport)")
    }

    // MARK: - VLC events

    fileprivate func handleState(from source: ObjectIdentifier?) {
        guard source == nil || source == ObjectIdentifier(vlc) else { return }  // event from a replaced player
        guard !remoteActive else { return }  // VLC was stopped for the server's player: its late events change nothing
        let state = vlc.state
        traceNote("state " + VLCMediaPlayerStateToString(state).replacingOccurrences(of: "VLCMediaPlayerState", with: ""))
        switch state {
        case .ended:
            if !startedPlaying {
                log("state Ended before playback started, wantPlaying \(wantPlaying), player \(playerTag)")
                checkStartSoon()
                setPlaying(false)
                break
            }
            finish()
        case .stopped:
            setPlaying(false)
            if !startedPlaying {
                log("state Stopped before playback started, wantPlaying \(wantPlaying), player \(playerTag)")
                checkStartSoon()
            } else if duration > 0 && position >= duration - 2 {
                finish()
            }
        case .paused:
            if let pending = pendingToggle, pending.wantPlaying, Date().timeIntervalSince(pending.at) < 2 {
                break  // stale pause event that arrived right after a play request
            }
            wantPlaying = false
            setPlaying(false)
            sinkClock(force: true)
        case .error:
            setPlaying(false)
            log("state Error, started \(startedPlaying), player \(playerTag)")
            if !startedPlaying {
                checkStartSoon()  // retry once with a new player, then report
            } else if let item = current {
                connection?.send(["type": "error", "item": item.id, "message": "VLC could not play the file"])
            }
        default:
            // opening / buffering / playing / esAdded. VLC flips to "buffering" during network
            // playback; while the user wants playback, those count as playing.
            if state == .playing || state == .esAdded {
                applyTracks()
                sinkMuteAgain()
            }
            setPlaying(state == .playing || wantPlaying)
        }
        updateNowPlaying()
    }

    fileprivate func handleTime(from source: ObjectIdentifier?) {
        guard source == nil || source == ObjectIdentifier(vlc), !remoteActive else { return }
        timeEvents += 1
        traceTimeEvents += 1
        if traceTimeEvents <= 3 { traceNote("time \(vlc.time.intValue)") }
        if !startedPlaying {
            startedPlaying = true
            startCheck?.cancel()
            startTimeout?.cancel()
            sinkMuteAgain()
            // Same values once more: a set made while the filters were opening (stream start) is not seen by
            // them. Re-setting only runs their callbacks, the chain stays.
            if let plan = appliedGain {
                let retry = soundRetry
                let vars = setSoundVariables(plan, bands: appliedBands)
                if retry { log("\(plan.logText) [retry after start]; \(vars)") }
            }
            if let target = seekAfterStart {
                seekAfterStart = nil
                log("seek to \(Int(target)) s now that playback started (queued jump)")
                vlc.time = VLCTime(int: Int32(target * 1000))
                position = target
                clock.position = target
                sinkRestartFit(afterSeek: true)
                return
            }
        }
        position = Double(vlc.time.intValue) / 1000
        sinkTimeSample()
        if let length = vlc.media?.length, length.intValue > 0 {
            duration = Double(length.intValue) / 1000
        }
        if !isPlaying && wantPlaying {  // time only advances while playing
            setPlaying(true)
            updateNowPlaying()
        }
    }

    private func setPlaying(_ value: Bool) {
        guard value != isPlaying else { return }
        isPlaying = value
        if let pending = pendingToggle, pending.wantPlaying == value {
            let ms = Int(Date().timeIntervalSince(pending.at) * 1000)
            connection?.send([
                "type": "log",
                "message": "\(value ? "play" : "pause") via \(pending.source): VLC state changed after \(ms) ms",
            ])
            pendingToggle = nil
        }
        report()
    }

    private func finish() {
        setPlaying(false)
        guard !endedSent, let item = current else { return }
        endedSent = true
        connection?.send(["type": "ended", "item": item.id])
        sinkClock(force: true)
    }

    private func report() {
        guard let item = current else { return }
        connection?.send([
            "type": "status", "item": item.id, "playing": isPlaying,
            "position": position, "duration": duration,
        ])
    }

    /// Select the audio track the server marked as default (FLAC in the MKVs) and the subtitle track
    /// for the chosen language (Settings → Lyrics / subtitles → Language).
    private func applyTracks() {
        guard !tracksApplied, let item = current else { return }
        let audio = trackIDs(vlc.audioTrackIndexes)
        let subtitles = trackIDs(vlc.videoSubTitlesIndexes)
        if item.isVideo && audio.isEmpty { return }  // streams not known yet, retry on the next event
        tracksApplied = true
        if item.isVideo, (lyricsCover && !Self.pictureStaysOnUnderLyrics)
            || (inBackground && PlayerSettings.keepVideoAudioInBackground) {
            videoHidden = false  // new media: its video track is on again, switch it off
            hideVideo()
        }
        if let ordinal = item.audioOrd, ordinal < audio.count {
            vlc.currentAudioTrackIndex = audio[ordinal]
        }
        if item.isVideo {
            if PlayerSettings.subtitlesOn, let ordinal = PlayerSettings.subtitleOrdinal(for: item),
               ordinal < subtitles.count {
                vlc.currentVideoSubTitleIndex = subtitles[ordinal]
            } else {
                vlc.currentVideoSubTitleIndex = -1
            }
        }
    }

    private func trackIDs(_ raw: [Any]?) -> [Int32] {
        (raw ?? []).compactMap { ($0 as? NSNumber)?.int32Value }.filter { $0 >= 0 }
    }

    // MARK: - Now Playing / remote commands

    /// Lock screen, Control Center, headphones and CarPlay's Now Playing. Never enable skipForward / skipBackward /
    /// seekForward / seekBackward: iOS and CarPlay then show ±N s buttons in place of Previous / Next (owner's choice).
    /// iPhone only: Shuffle, Repeat and Love (the Apple TV stays as it is).
    private func setupRemoteCommands() {
        let center = MPRemoteCommandCenter.shared()
        center.playCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.play(source: "system") }
            return .success
        }
        center.pauseCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.pause(source: "system") }
            return .success
        }
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.togglePlay(source: "system") }
            return .success
        }
        center.nextTrackCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.next() }
            return .success
        }
        center.previousTrackCommand.addTarget { [weak self] _ in
            MainActor.assumeIsolated { self?.previous() }
            return .success
        }
        center.changePlaybackPositionCommand.addTarget { [weak self] event in
            guard let event = event as? MPChangePlaybackPositionCommandEvent else { return .commandFailed }
            let target = event.positionTime
            MainActor.assumeIsolated { self?.seek(to: target) }
            return .success
        }
        #if os(iOS)
        center.changeShuffleModeCommand.isEnabled = true
        center.changeShuffleModeCommand.addTarget { [weak self] event in
            guard let event = event as? MPChangeShuffleModeCommandEvent else { return .commandFailed }
            let on = event.shuffleType != .off
            MainActor.assumeIsolated {
                self?.log("remote: system shuffle \(on ? "on" : "off")")
                self?.connection?.command("shuffle", ["on": on])
            }
            return .success
        }
        center.changeRepeatModeCommand.isEnabled = false  // always repeat all: no repeat control on the lock screen / CarPlay
        center.likeCommand.localizedTitle = "Love"
        center.likeCommand.localizedShortTitle = "Love"
        center.likeCommand.isEnabled = true
        center.likeCommand.addTarget { [weak self] _ in
            let sent: Bool = MainActor.assumeIsolated {
                guard let self, let item = self.current else { return false }
                let on = item.loved != true
                self.log("remote: system love \(on ? "on" : "off") '\(item.title)'")
                self.connection?.command("love", ["id": item.id, "on": on])
                return true
            }
            return sent ? .success : .noActionableNowPlayingItem
        }
        center.dislikeCommand.isEnabled = false
        center.bookmarkCommand.isEnabled = false
        syncSystemControls()
        #endif
    }

    #if os(iOS)
    /// Shuffle / Love on the system Now Playing follow the queue state and the current item's heart, whoever
    /// changed them (in-app buttons, web remote, the system controls). Called on every state and item change.
    func syncSystemControls() {
        let center = MPRemoteCommandCenter.shared()
        let state = connection?.state
        let shuffle: MPShuffleType = state?.shuffle == true ? .items : .off
        if center.changeShuffleModeCommand.currentShuffleType != shuffle {
            center.changeShuffleModeCommand.currentShuffleType = shuffle
        }
        if center.changeRepeatModeCommand.currentRepeatType != .all {
            center.changeRepeatModeCommand.currentRepeatType = .all
        }
        let loved = current?.loved == true
        if center.likeCommand.isActive != loved { center.likeCommand.isActive = loved }
    }
    #endif

    /// iPhone: while only the sound of a video plays (background, lyrics view) it is "audio", because iOS can pause
    /// "video" playing in the background. Apple TV: always the item's real type. tvOS shows a system "Now Playing"
    /// banner ("To open player, hold ...") whenever the media type changes, so switching the lyrics view on and off for
    /// a video flashed it on every press (v0.18.0).
    private func nowPlayingMediaType(_ item: MediaItem) -> MPNowPlayingInfoMediaType {
        #if os(tvOS)
        return item.kind == "video" ? .video : .audio
        #else
        return item.isVideo && !videoHidden ? .video : .audio
        #endif
    }

    private func updateNowPlaying() {
        guard let item = current, !remoteActive else {  // the server's player: no system Now Playing on the iPhone
            MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
            return
        }
        var info: [String: Any] = [
            MPMediaItemPropertyTitle: item.title,
            MPMediaItemPropertyPlaybackDuration: duration,
            MPNowPlayingInfoPropertyElapsedPlaybackTime: position,
            MPNowPlayingInfoPropertyPlaybackRate: isPlaying ? 1.0 : 0.0,
            MPNowPlayingInfoPropertyMediaType: nowPlayingMediaType(item).rawValue,
        ]
        if let artist = item.artist { info[MPMediaItemPropertyArtist] = artist }
        if let album = item.album { info[MPMediaItemPropertyAlbumTitle] = album }
        if let artwork, artworkFor == item.id { info[MPMediaItemPropertyArtwork] = artwork }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
    }

    private func fetchArtwork(for item: MediaItem) {
        artwork = nil
        artworkFor = nil
        guard item.art == true else { return }
        let id = item.id
        let url = item.artURL
        Task {
            guard let (data, response) = try? await Net.data(from: url),
                  (response as? HTTPURLResponse)?.statusCode == 200,
                  let image = UIImage(data: data),
                  self.current?.id == id else { return }
            self.artwork = MPMediaItemArtwork(boundsSize: image.size) { _ in image }
            self.artworkFor = id
            self.updateNowPlaying()
        }
    }
}

#if os(iOS)
extension PlayerEngine {
    /// Diagnostic: VLC's own audio messages for the next 5 s go to the server log as one entry (VLCLogTap.swift).
    fileprivate func vlcLogWindow(_ label: String) {
        let (id, previous) = VLCLogTap.shared.begin(label)
        if let previous { sendVLCLog(previous) }
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 5_000_000_000)
            guard let self, let text = VLCLogTap.shared.end(id) else { return }
            self.sendVLCLog(text)
        }
    }

    /// Diagnostic: which audio filter modules VLC loads after the chain was set (VLC logs `using audio filter module
    /// "compressor"` when the limiter really runs), as one line ~8 s later (the next stream start may come later).
    fileprivate func watchFilterModules(_ chain: String) {
        let id = VLCLogTap.shared.watchFilters()
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 8_000_000_000)
            guard let self, let names = VLCLogTap.shared.takeFilters(id) else { return }
            self.log("vlc audio filter modules after '\(chain)': \(names.isEmpty ? "none loaded yet" : names.joined(separator: ", "))")
        }
    }

    /// Diagnostic: a gain change must not restart the audio filters. VLC logs `removing module "equalizer"` /
    /// `"compressor"` when it does (an audible gap); report what it logged within 3 s.
    fileprivate func watchFilterRestart(_ why: String) {
        let id = VLCLogTap.shared.watchRemovals()
        let generation = loadGeneration
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard let self, let names = VLCLogTap.shared.takeRemovals(id) else { return }
            guard generation == self.loadGeneration else {  // a new stream removes the filters anyway
                self.log("vlc filters after gain change [\(why)]: not checked (track changed within 3 s)")
                return
            }
            let filters = names.filter { $0 == "equalizer" || $0 == "compressor" }
            self.log("vlc filters after gain change [\(why)]: " + (filters.isEmpty
                ? "no restart (ok)" : "RESTARTED, removed \(filters.joined(separator: ", "))"))
        }
    }

    /// The server keeps 1500 characters per log line: split into at most 3 parts.
    private func sendVLCLog(_ text: String) {
        var rest = Substring(text)
        var part = 1
        while !rest.isEmpty && part <= 3 {
            let chunk = rest.prefix(1400)
            log(part == 1 ? String(chunk) : "vlc log (part \(part)): " + chunk)
            rest = rest.dropFirst(chunk.count)
            part += 1
        }
    }
}

extension PlayerEngine {
    /// Phone calls / Siri pause and resume playback; unplugging headphones (or AirPods out) pauses,
    /// like every iOS music app.
    fileprivate func observeAudioSession() {
        let center = NotificationCenter.default
        center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] note in
            let info = note.userInfo ?? [:]
            let type = (info[AVAudioSessionInterruptionTypeKey] as? UInt).flatMap(AVAudioSession.InterruptionType.init)
            let options = AVAudioSession.InterruptionOptions(rawValue: info[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0)
            MainActor.assumeIsolated {
                guard let self else { return }
                switch type {
                case .began:
                    self.resumeAfterInterruption = self.wantPlaying
                    if self.wantPlaying { self.pause(source: "interruption") }
                case .ended:
                    try? AVAudioSession.sharedInstance().setActive(true)
                    if self.resumeAfterInterruption, options.contains(.shouldResume) { self.play(source: "interruption") }
                    self.resumeAfterInterruption = false
                default:
                    break
                }
            }
        }
        center.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] note in
            let reason = (note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt)
                .flatMap(AVAudioSession.RouteChangeReason.init)
            MainActor.assumeIsolated {
                guard let self else { return }
                self.vlcLogWindow("route change, reason \(reason.map { String($0.rawValue) } ?? "?") (1 new device, 2 device gone, 3 category, 4 override, 6 wake, 7 no route, 8 config)")
                self.updateSoundProfile("route change")
                guard reason == .oldDeviceUnavailable, self.wantPlaying else { return }
                self.pause(source: "headphones removed")
            }
        }
    }
}
#endif

// MARK: - atv-audio / ATV-Server (Apple TV and iPhone: a separate program plays the sound, see AtvAudio)

extension PlayerEngine {
    /// sound {processed, gain, freqs, bands} for the sink when it changed (`force`: on connect / sink connect).
    private func sinkSound(force: Bool = false) {
        let processed = SoundSettings.processed
        // atv-audio's own curve for an app preset (0.18.45): the server's values, so the Apple TV on the headphones
        // sounds like the web player / TV Player with the same preset
        let gain = processed ? SoundSettings.gainPlan(loudnessGain: levelGain, forSink: true).total : 0
        let bands: [Float] = processed ? SoundSettings.curve(forSink: true).1 : Array(repeating: 0, count: SoundSettings.frequencies.count)
        func r(_ value: Float) -> Double { (Double(value) * 100).rounded() / 100 }
        let key = "\(processed)|\(r(gain))|\(bands.map(r))"
        guard force || key != sentSound else { return }
        sentSound = key
        connection?.send([
            "type": "sound", "processed": processed, "gain": r(gain),
            "freqs": SoundSettings.frequencies.map(r), "bands": bands.map(r),
        ])
    }

    /// clock {item, position, at (server time), state} for the sink: every 0.25 s while playing (sinkTimer), at once
    /// on pause / seek / stall / end. Nothing before the first pong (no server time yet).
    private func sinkClock(force: Bool = false) {
        guard sinkActive, let item = current else { return }
        let now = ServerClock.now()
        guard let at = connection?.serverClock.serverTime(now) else { return }
        let state: String
        var reported = position
        if endedSent {
            state = "ended"
            reported = max(position, livePosition)
        } else if !wantPlaying {
            state = "paused"
            reported = sinkSeekPending ? position : livePosition  // right after a seek VLC may still show the old time
        } else if !startedPlaying || sinkWaiting || awaitingDisplay || now - lastSampleAt > 1
                    || positionFit.count < (sinkSeekPending ? 2 : 1) {
            state = "stalled"  // not started, buffering, or a seek that has not played yet
        } else {
            state = "playing"
            reported = positionFit.position(at: now) ?? livePosition
        }
        guard force || state == "playing" || state != sentClockState else { return }
        sentClockState = state
        connection?.send(["type": "clock", "item": item.id, "position": reported, "at": at, "state": state])
    }

    /// Seek / resume: the position fit starts again; after a seek "playing" waits until VLC's time has moved twice
    /// (VLC shows the target at once, before playback really continues).
    private func sinkRestartFit(afterSeek: Bool) {
        positionFit.reset()
        sinkSeekPending = afterSeek
        if afterSeek { lastSampleTime = -1 }
        lastSampleAt = 0
        sinkClock(force: true)
    }

    /// A VLC time event: one sample for the fit when the time moved.
    private func sinkTimeSample() {
        guard position != lastSampleTime else { return }
        let now = ServerClock.now()
        lastSampleTime = position
        lastSampleAt = now
        positionFit.add(wall: now, time: position)
        if positionFit.count >= 2 { sinkSeekPending = false }
    }

    /// A new stream may come up with its sound on: mute again while atv-audio plays it.
    private func sinkMuteAgain() {
        if sinkActive { setMuted(true) }
    }
}

extension PlayerEngine {
    /// Settings → Sound output = ATV-Server (never in no-server mode: there is no sink there; never away from home: the
    /// headphones are at home). Apple TV only: the iPhone never plays muted for the sink any more, the server's player
    /// plays its queue (0.19.5, remoteActive).
    private var sinkChosen: Bool {
        #if os(iOS)
        return false
        #else
        return AtvAudio.inUse
        #endif
    }

    /// The sink can play: server connected, sink connected, its output present.
    private var sinkTargetUsable: Bool {
        serverLinkUp && !Config.localMode && connection?.state?.sink?.isUsable == true
    }

    /// Item start. With atv-audio chosen VLC is muted for every item, whatever the sink's state (the TV never plays
    /// its own sound in this mode). A server load with autoplay waits for the sink's `ready` (max 3 s) when the sink
    /// and its output are there; otherwise it starts muted, or holds with the notice once per loss (checkSinkTarget).
    fileprivate func beginSinkItem(_ item: MediaItem, autoplay: Bool, fromServer: Bool) {
        sinkWaitTask?.cancel()
        sinkWaiting = false
        sinkStartPending = false
        positionFit.reset()
        lastSampleTime = -1
        lastSampleAt = 0
        sinkSeekPending = false
        sentClockState = ""
        if sinkChosen != sinkActive {
            setSinkActive(sinkChosen, log: "atv-audio: \(sinkChosen ? "on" : "off") at '\(item.title)', VLC \(sinkChosen ? "muted" : "sound on"); \(AtvAudio.statusText(connection?.state?.sink))")
        }
        guard sinkActive else { return }
        setMuted(true)  // new media: once more
        if fromServer {
            sinkHadItem = sinkReadyItem == item.id
            sinkReadyItem = nil
        }
        guard autoplay else { return }
        acknowledgeNotice("play")  // an item that starts playing ends a "playback paused" notice
        guard sinkTargetUsable else {
            if !checkSinkTarget("not available at the start of '\(item.title)'") {
                log("atv-audio: '\(item.title)' starts muted without atv-audio; \(sinkTargetText)")
            }
            return
        }
        guard fromServer else { return }  // the app's own reopen: the sink follows the clock
        sinkWaiting = true
        sinkWaitStart = ServerClock.now()
        let generation = loadGeneration
        sinkWaitTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: 3_000_000_000)
            guard let self, !Task.isCancelled, generation == self.loadGeneration, self.sinkWaiting else { return }
            if self.sinkHadItem {  // e.g. the TV reconnected: the sink got no new load, it has the item open
                self.log("atv-audio: no ready within 3 s, the sink already has '\(item.title)' open -> starting")
            } else {
                self.log("atv-audio: timeout, starting muted")
            }
            self.endSinkWait()
        }
    }

    /// Route + mute + the 0.25 s clock timer. `log`: the one line for this switch (nil = none).
    fileprivate func setSinkActive(_ on: Bool, log line: String?) {
        guard on != sinkActive else { return }
        sinkActive = on
        setMuted(on)
        sinkTimer?.invalidate()
        sinkTimer = nil
        sentClockState = ""
        if on {
            sinkClock(force: true)  // before the route: a sink that opens the item then opens it at the TV's position
        }
        connection?.send(["type": "route", "sink": on])
        if on {
            let timer = Timer(timeInterval: 0.25, repeats: true) { [weak self] _ in
                MainActor.assumeIsolated { self?.sinkClock() }
            }
            RunLoop.main.add(timer, forMode: .common)
            sinkTimer = timer
        }
        if let line { log(line) }
    }

    /// VLC's own sound off / on. Only touched once atv-audio has muted it (with the TV's sound nothing changes).
    fileprivate func setMuted(_ on: Bool) {
        guard on || vlcMuted else { return }
        let audio: VLCAudio? = vlc.audio
        audio?.isMuted = on
        vlcMuted = on
    }

    /// The start waited for the sink: start VLC now (if the TV's mode switch is done and playback is still wanted).
    fileprivate func endSinkWait() {
        guard sinkWaiting else { return }
        sinkWaiting = false
        sinkWaitTask?.cancel()
        guard sinkStartPending else { return }
        sinkStartPending = false
        guard wantPlaying, let item = current, !awaitingDisplay else { return }
        vlc.play()
        armStartTimeout(for: item)
    }

    /// What is missing, for the notice and the log.
    private var sinkTargetText: String {
        if !serverLinkUp { return "ATV-Server: no connection to the server" }
        guard let sink = connection?.state?.sink, sink.isConnected else { return "ATV-Server is not connected" }
        guard let output = sink.output else { return "ATV-Server: no output found" }
        return "ATV-Server: \(AtvAudio.outputName(output)) not connected"
    }

    /// The atv-audio target is missing while playback is wanted: pause (the sink pauses with the TV) and a notice that
    /// stays until ⏯ / Play or Back. Once per loss: re-armed only when the target is usable again, so a Play while
    /// the headphones are still off plays (no sound) without a second notice. True when it paused.
    @discardableResult
    fileprivate func checkSinkTarget(_ why: String) -> Bool {
        guard sinkActive else { return false }
        if sinkTargetUsable {
            sinkLossArmed = true
            return false
        }
        guard sinkLossArmed, wantPlaying else { return false }
        sinkLossArmed = false
        pause(source: "atv-audio")
        showNotice("\(sinkTargetText) — playback paused")
        log("atv-audio: \(why) -> paused (notice); \(AtvAudio.statusText(connection?.state?.sink))")
        return true
    }

    /// Notice that stays until acknowledged (acknowledgeNotice), over the player and the menus.
    private func showNotice(_ text: String) {
        notice = text
    }

    /// Server notice (0.29.0+), e.g. "The headphones went to the TV Player — playback paused" (the server paused us
    /// already) or a refused codec switch: shown like the atv-audio notices, until Play / Back.
    func serverNotice(_ text: String) {
        log("notice from the server: \(text)")
        showNotice(String(text.prefix(200)))
    }

    /// Settings → Sound output → Codec (atv-audio on Bluetooth headphones that offer aptX HD and aptX Adaptive). The
    /// switch cuts the sound for 2-4 s, so: pause, ask the server, wait until state.sink shows the codec (max 12 s),
    /// resume if it was playing.
    func setSinkCodec(_ codec: String) {
        guard sinkActive, connection?.state?.sink?.output?.codec != codec else { return }
        let resume = wantPlaying && current != nil
        if resume { pause(source: "settings: codec") }
        log("atv-audio: codec -> \(codec)\(resume ? ", paused until the switch is done" : "")")
        codecTask?.cancel()
        codecTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 700_000_000)  // the paused status reaches the server first
            guard let self, !Task.isCancelled else { return }
            self.connection?.send(["type": "sink_codec", "codec": codec])
            var done = false
            for _ in 0..<48 {
                try? await Task.sleep(nanoseconds: 250_000_000)
                if Task.isCancelled { return }
                if self.connection?.state?.sink?.output?.codec == codec, self.connection?.state?.sink?.isUsable == true {
                    done = true
                    break
                }
            }
            self.log("atv-audio: codec \(codec) \(done ? "in use" : "not confirmed within 12 s"); \(AtvAudio.statusText(self.connection?.state?.sink))")
            guard resume, !self.wantPlaying else { return }
            if done { try? await Task.sleep(nanoseconds: 800_000_000) }  // the sink reopens its output
            self.play(source: "settings: codec switched")
        }
    }

    /// ⏯ / Play ("play") or Back out of the player ("back") clears the notice. True when one was shown.
    @discardableResult
    func acknowledgeNotice(_ how: String) -> Bool {
        guard notice != nil else { return false }
        notice = nil
        log("atv-audio: notice acknowledged (\(how))")
        return true
    }

    /// Play pressed while atv-audio is missing and its loss was not shown yet: the notice instead of starting.
    fileprivate func sinkHoldsPlay() -> Bool {
        guard sinkActive, !sinkTargetUsable, sinkLossArmed else { return false }
        sinkLossArmed = false
        showNotice("\(sinkTargetText) — playback paused")
        log("atv-audio: not available at play -> paused (notice); \(AtvAudio.statusText(connection?.state?.sink))")
        return true
    }

    /// Server: {"type": "sink_ready", "id": …}, the sink has the item open and buffered.
    func sinkReady(_ id: Int) {
        sinkReadyItem = id
        guard sinkWaiting, current?.id == id else { return }
        log("atv-audio: ready after \(Int((ServerClock.now() - sinkWaitStart) * 1000)) ms")
        endSinkWait()
    }

    /// state.sink changed (or the first state on a new socket): config again when the sink (re)connects; its loss or
    /// its output's pauses playback with the notice (VLC stays muted).
    func sinkChanged(from old: SinkState?, to new: SinkState?) {
        let away = new?.away == true
        if away != Config.serverSaysAway {  // the server's view of where this iPhone is (0.30.2): output again
            Config.serverSaysAway = away
            log("atv-audio: the server sees this device \(away ? "away from home" : "at home")")
            sendSinkConfig()
            updateSoundProfile(away ? "away from home" : "at home")
        } else if new?.isConnected == true, old?.isConnected != true { sendSinkConfig() }
        guard sinkActive else { return }
        if old?.isUsable == true, new?.isUsable != true {
            log("atv-audio: \(new?.isConnected == true ? "output gone" : "disconnected"); VLC stays muted; \(AtvAudio.statusText(new))")
        } else if old?.isUsable != true, new?.isUsable == true {
            log("atv-audio: available again; \(AtvAudio.statusText(new))")
        }
        checkSinkTarget(new?.isConnected == true ? "output lost" : "sink disconnected")
        if sinkWaiting, !sinkTargetUsable {
            log("atv-audio: lost while waiting for ready, starting muted")
            endSinkWait()
        }
    }

    /// On connect and when the sink connects: route, sound, lip sync (and the clock while it plays).
    func sendSinkConfig() {
        serverLinkUp = !Config.localMode
        #if os(iOS)
        refreshRemoteMode("connected")
        guard !Config.localMode else { return }
        connection?.send(["type": "server_play", "on": remoteActive])
        if remoteActive { sendServerSound(force: true) }
        return
        #else
        if sinkChosen != sinkActive {
            setSinkActive(sinkChosen, log: "atv-audio: \(sinkChosen ? "on" : "off") (connected), VLC \(sinkChosen ? "muted" : "sound on")")
        }
        connection?.send(["type": "route", "sink": sinkActive])
        sinkSound(force: true)
        connection?.send(["type": "lip_sync", "ms": AtvAudio.lipSyncMs])
        sinkClock(force: true)
        #endif
    }

    /// Settings → Sound output: applies at once. During playback it pauses with a notice that stays until Play
    /// (going to atv-audio mid-song: VLC muted, the sink opens the current item at the TV's position).
    func soundOutputChanged() {
        #if os(iOS)
        // iPhone: ATV-Server = the server's player plays the queue (0.19.5). Like every Sound output change it pauses
        // with a notice; the queue stays where it is.
        let changed = serverPlays != remoteActive
        defer { updateSoundProfile("sound output", outputChanged: changed) }
        guard changed else { return }
        let playing = remoteActive ? isPlaying : (wantPlaying && current != nil)
        if !remoteActive, playing { pause(source: "settings: sound output") }
        let at = remoteActive ? remotePosition : livePosition
        refreshRemoteMode("Sound output changed")
        var message: [String: Any] = ["type": "server_play", "on": remoteActive]
        if remoteActive {
            message["position"] = at
            remoteBase = (at, Date(), false)
            isPlaying = false
            remoteTick()
        }
        connection?.send(message)
        if remoteActive { sendServerSound(force: true) }
        guard playing else { return }
        showNotice("Sound output changed to \(remoteActive ? "ATV-Server" : "iPhone") — playback paused")
        log("Sound output changed -> paused (notice)")
        return
        #else
        // Apple TV and atv-audio keep their own Equalizer / Boost / Loudness; a real change also applies the output rule
        let changed = sinkChosen != sinkActive
        defer { updateSoundProfile("sound output", outputChanged: changed) }
        guard changed else { return }
        let playing = wantPlaying && current != nil
        if playing { pause(source: "settings: sound output") }
        setSinkActive(sinkChosen, log: "atv-audio: Sound output -> \(sinkChosen ? "atv-audio, VLC muted" : "Apple TV, VLC sound on")\(current.map { " at '\($0.title)'" } ?? ""); \(AtvAudio.statusText(connection?.state?.sink))")
        endSinkWait()
        // missing right now while playing: the change notice is the one for it; paused: the first Play shows the loss
        sinkLossArmed = playing ? sinkTargetUsable : true
        guard playing else { return }
        showNotice("Sound output changed to \(sinkChosen ? "ATV-Server" : "Apple TV") — playback paused")
        log("atv-audio: sound output changed -> paused (notice)")
        #endif
    }

    /// The server socket failed: the sink gets no clock (and no stream) any more. VLC stays muted.
    func serverConnectionLost() {
        guard serverLinkUp else { return }
        serverLinkUp = false
        checkSinkTarget("server connection lost")
        endSinkWait()
    }

    /// Settings → Lip sync: sent live.
    func lipSyncChanged() {
        connection?.send(["type": "lip_sync", "ms": AtvAudio.lipSyncMs])
    }

    /// Quick panel Volume row: the sink's output volume (the headphones' own), 0…100 %.
    func setSinkVolume(_ percent: Int, muted: Bool) {
        connection?.send(["type": "volume", "percent": min(100, max(0, percent)), "muted": muted])
    }
}

// MARK: - iPhone on the server's player (Sound output ATV-Server, 0.19.5; server 0.31.0)

extension PlayerEngine {
    /// The server's player should play this queue: iPhone, Sound output ATV-Server, with the server, at home.
    var serverPlays: Bool {
        #if os(iOS)
        return AtvAudio.inUse && !Config.localMode
        #else
        return false
        #endif
    }

    /// Enter / leave the mode when the choice, the server mode or the at-home state changed. Entering stops VLC (the
    /// queue's position is in the server's state); leaving needs nothing here (the server sends the item, paused).
    func refreshRemoteMode(_ why: String) {
        let want = serverPlays
        guard want != remoteActive else { return }
        if want {
            if wantPlaying { pause(source: "server's player") }
            loadGeneration += 1  // cancels the start / stall / seek watchdogs of the local item
            startCheck?.cancel()
            startTimeout?.cancel()
            diagTask?.cancel()
            seekWatch?.cancel()
            traceTask?.cancel()
            lyricsWatch?.cancel()
            backgroundWatch?.cancel()
            settleTask?.cancel()
            wantPlaying = false
            pendingToggle = nil
            vlc.stop()
            remoteVideoID = nil
            remoteActive = true
            isPlaying = false
            remoteBase = (position, Date(), false)
            log("ATV-Server: the server's player plays this queue, the iPhone shows it (\(why)); VLC stopped")
            if let state = connection?.state { applyRemoteState(state) }
        } else {
            stopRemoteVideo(nil)
            remoteActive = false
            pictureSettling = false
            isPlaying = false
            log("ATV-Server: off, the iPhone plays the queue itself again (\(why))")
        }
        updateNowPlaying()
    }

    /// Every server state (ServerConnection): in the mode, the queue's item, play state and position come from it.
    func remoteStateChanged(_ state: SessionState) {
        guard remoteActive else { return }
        applyRemoteState(state)
    }

    private func applyRemoteState(_ state: SessionState) {
        if let item = state.current {
            if current?.id != item.id {
                current = item
                levelGain = SoundSettings.levelGain(for: item)
                fetchArtwork(for: item)
                #if os(iOS)
                syncSystemControls()
                #endif
            } else {
                refreshLinks(item)
            }
        } else if current != nil {
            current = nil
        }
        let playing = state.playing == true
        var at = state.position ?? 0
        if playing, let from = state.positionAt, let now = state.serverTime { at += max(0, now - from) }
        remoteBase = (at, Date(), playing)
        duration = state.duration ?? current?.duration ?? 0
        if isPlaying != playing { isPlaying = playing }
        if current?.isVideo != true, pictureSettling { pictureSettling = false }
        remoteTick()
    }

    /// The position the server's player is at now (runs on from the last state while it plays).
    var remotePosition: Double {
        var at = remoteBase.position + (remoteBase.playing ? Date().timeIntervalSince(remoteBase.at) : 0)
        if duration > 0 { at = min(at, duration) }
        return max(0, at)
    }

    /// The UI clock in the mode (the ticker calls it twice a second).
    func remoteTick() {
        position = remotePosition
        if abs(clock.position - position) >= 0.25 { clock.position = position }
        if abs(clock.duration - duration) >= 0.5 { clock.duration = duration }
        remoteVideoSync()
    }

    /// Where the picture should be: the server player's position, minus Lip sync (sound that much earlier = the
    /// picture that much later).
    private var remoteVideoTarget: Double { max(0, remotePosition - Double(AtvAudio.lipSyncMs) / 1000) }

    /// The music video's picture on the iPhone while the server plays the sound (0.19.5): a VLC with the video track
    /// only, started at the server's position, paused / played with it, and kept on it: up to 1 s off is corrected by
    /// running slightly faster / slower (no audio, so nothing to hear), more by a seek. Not in the background or the
    /// lyrics view (stopped there; a picture-only VLC must never lose its video track, it would have no stream at all).
    fileprivate func remoteVideoSync() {
        guard remoteActive else { return }
        guard let item = current, item.isVideo, !inBackground, !lyricsCover else {
            stopRemoteVideo(nil)
            if pictureSettling != (current?.isVideo == true) { pictureSettling = current?.isVideo == true }
            return
        }
        if remoteVideoID != item.id || [VLCMediaPlayerState.stopped, .ended, .error].contains(vlc.state) {
            if remoteVideoID == item.id, Date().timeIntervalSince(remoteVideoLoadedAt) < 5 { return }  // still opening
            loadRemoteVideo(item)
            return
        }
        let t = Double(vlc.time.intValue) / 1000
        if !remoteVideoStarted {
            guard t > 0 else { return }  // first picture not there yet
            remoteVideoStarted = true
            log(String(format: "ATV-Server video: picture of '%@' up after %.1f s, at %.1f s (server %.1f s)",
                       item.title, Date().timeIntervalSince(remoteVideoLoadedAt), t, remoteVideoTarget))
        }
        if pictureSettling { pictureSettling = false }
        let wantPlay = remoteBase.playing
        if wantPlay, !vlc.isPlaying {
            vlc.play()
        } else if !wantPlay, vlc.isPlaying {
            vlc.pause()
        }
        let target = remoteVideoTarget
        let drift = t - target  // > 0: the picture is ahead
        if abs(drift) > 1.0 || (!wantPlay && abs(drift) > 0.3) {
            guard Date().timeIntervalSince(remoteLastSeek) > 2 else { return }
            remoteLastSeek = Date()
            vlc.rate = 1
            vlc.time = VLCTime(int: Int32(target * 1000))
            log(String(format: "ATV-Server video: %.1f s off the server -> seek to %.1f s", drift, target))
            return
        }
        let rate: Float = abs(drift) < 0.06 || !wantPlay ? 1 : Float(1 - max(-0.1, min(0.1, drift * 0.25)))
        if abs(vlc.rate - rate) > 0.005 { vlc.rate = rate }
        if abs(drift) >= 0.2, Date().timeIntervalSince(remoteLastSyncLog) > 30 {
            remoteLastSyncLog = Date()
            log(String(format: "ATV-Server video: %.2f s off the server, rate %.2f", drift, rate))
        }
    }

    private func loadRemoteVideo(_ item: MediaItem) {
        let target = remoteVideoTarget
        let media = VLCMedia(url: item.mediaURL)
        media.addOption(":no-audio")  // no sound of the iPhone's own (it would open a Bluetooth stream to the same headphones)
        media.addOption(":network-caching=1500")
        if target > 1 { media.addOption(":start-time=\(Int(target))") }
        vlc.rate = 1
        vlc.media = media
        vlc.play()  // played until the first picture, then it follows the server (paused or playing)
        remoteVideoID = item.id
        remoteVideoStarted = false
        remoteVideoLoadedAt = Date()
        remoteLastSeek = Date()
        pictureSettling = true  // the artwork until the first picture
        log(String(format: "ATV-Server video: picture of '%@' at %.1f s (no sound here)", item.title, target))
    }

    /// Stops the picture-only player (`why` logged when something was loaded).
    fileprivate func stopRemoteVideo(_ why: String?) {
        guard remoteVideoID != nil else { return }
        remoteVideoID = nil
        remoteVideoStarted = false
        vlc.stop()
        vlc.rate = 1
        if current?.isVideo == true { pictureSettling = true }
        if let why { log("ATV-Server video: stopped (\(why))") }
    }

    /// Play / Pause in the mode: a command for the server's player. iOS system commands (lock screen, the iPhone's own
    /// Bluetooth link to the headphones) are ignored: the headphones' buttons reach the server's player directly, and a
    /// second toggle from the iPhone would undo theirs.
    fileprivate func remoteCommand(_ command: String, source: String) {
        guard source != "system" else {
            log("\(command) via system ignored: the server's player plays this queue (its headphone buttons go there)")
            return
        }
        if command == "play" { acknowledgeNotice("play") }
        log("\(command) requested via \(source) -> the server's player")
        connection?.command(command)
        remoteBase = (remotePosition, Date(), command == "play")
        isPlaying = command == "play"
        remoteTick()
    }

    /// Equalizer / Boost / Loudness (the ATV-Server sound profile) for the server's player; it applies them per track.
    func sendServerSound(force: Bool = false) {
        guard remoteActive else { return }
        let (pre, bands) = SoundSettings.customValues()
        let preamp = Int(pre.rounded())
        let custom = bands.map { Int($0.rounded()) }
        let key = "\(SoundSettings.preset)|\(SoundSettings.boost)|\(SoundSettings.loudness.rawValue)|\(preamp)|\(custom)"
        guard force || key != sentServerSound else { return }
        sentServerSound = key
        let curve: [String: Any] = ["preamp": preamp, "bands": custom]
        connection?.send([
            "type": "server_sound", "preset": SoundSettings.preset, "boost": SoundSettings.boost,
            "loudness": SoundSettings.loudness.rawValue, "custom": curve,
        ])
    }
}

extension PlayerEngine: VLCMediaPlayerDelegate {
    nonisolated func mediaPlayerStateChanged(_ aNotification: Notification) {
        let source = (aNotification.object as AnyObject?).map(ObjectIdentifier.init)
        Task { @MainActor in self.handleState(from: source) }
    }

    nonisolated func mediaPlayerTimeChanged(_ aNotification: Notification) {
        let source = (aNotification.object as AnyObject?).map(ObjectIdentifier.init)
        Task { @MainActor in self.handleTime(from: source) }
    }
}
