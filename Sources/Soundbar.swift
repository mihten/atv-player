import Foundation
import Network

/// The soundbar the Apple TV's sound goes to (TV -> HDMI ARC -> Sennheiser AMBEO Soundbar), for the quick menu's Soundbar
/// page: volume + mute, sound mode, AMBEO on/off and the AMBEO level of the current sound mode, Night mode (on/off + its
/// level) and Voice enhancement.
/// Found over Bonjour (`_sennheiser._tcp`, its TXT record carries `ip=`), so no address is built into the app; the last
/// address found is used at once next time. Its local HTTP API needs no login:
///   GET /api/getData?path=<path>&roles=value               -> [ {"type": T, T: value} ]
///   GET /api/setData?path=<path>&role=value&value=<typed>  -> true
/// The state is read when the quick menu opens, when the Soundbar page opens and after each change (no polling).
@MainActor
final class Soundbar: ObservableObject {
    static let shared = Soundbar()
    static let serviceType = "_sennheiser._tcp"
    static let foundKey = "soundbarFound"

    /// Sound modes (path value, shown name) in the soundbar's own order.
    static let modes: [(value: String, name: String)] = [
        ("adaptive", "Adaptive"), ("music", "Music"), ("movie", "Movie"), ("news", "News"), ("neutral", "Neutral"),
        ("sports", "Sports"),
    ]
    /// AMBEO levels (path value, shown name); the soundbar keeps one per sound mode.
    static let levels: [(value: String, name: String)] = [("light", "Light"), ("standard", "Regular"), ("boost", "Boost")]
    /// Night mode levels (path value, shown name): one for all sound modes.
    static let nightLevels: [(value: String, name: String)] = [("soft", "Soft"), ("normal", "Normal"), ("strong", "Strong")]

    struct State: Equatable {
        var volume: Int
        var muted: Bool
        var mode: String
        var ambeo: Bool
        var level: String
        var night: Bool
        var nightLevel: String
        var voice: Bool
    }

    /// http://<address> of the soundbar; nil until one is known.
    @Published private(set) var base: URL?
    /// Its last read state; nil while unknown or not answering.
    @Published private(set) var state: State?

    private var browser: NWBrowser?
    /// Changes go out one after another (◀▶ can be faster than the soundbar's answer).
    private var writes: Task<Void, Never>?

    private enum Path {
        static let volume = "player:volume"
        static let mute = "settings:/mediaPlayer/mute"
        static let mode = "settings:/popcorn/audio/audioPresets/audioPreset"
        static let ambeo = "settings:/popcorn/audio/ambeoModeStatus"
        static func level(_ mode: String) -> String { "settings:/popcorn/audio/audioPresets/ambeoModeLevel_\(mode)" }
        static let night = "settings:/popcorn/audio/nightModeStatus"
        static let nightLevel = "settings:/popcorn/audio/nightModeLevel"
        static let voice = "settings:/popcorn/audio/voiceEnhancement"
    }

    private init() {
        if let saved = UserDefaults.standard.string(forKey: Self.foundKey), let url = URL(string: saved) { base = url }
    }

    static func modeName(_ value: String) -> String { modes.first { $0.value == value }?.name ?? value.capitalized }
    static func levelName(_ value: String) -> String { levels.first { $0.value == value }?.name ?? value.capitalized }
    static func nightLevelName(_ value: String) -> String {
        nightLevels.first { $0.value == value }?.name ?? value.capitalized
    }

    /// "Music · AMBEO · Night · Voice · 32" (only what is on) / "Music · Muted"; "—" while unknown.
    var status: String {
        guard let state else { return "—" }
        return [Self.modeName(state.mode), state.ambeo ? "AMBEO" : nil, state.night ? "Night" : nil,
                state.voice ? "Voice" : nil, state.muted ? "Muted" : "\(state.volume)"]
            .compactMap { $0 }.joined(separator: " · ")
    }

    // MARK: - Finding it

    /// Read the state (or look for the soundbar first).
    func refresh() {
        guard base != nil else { browse(); return }
        Task { await read() }
    }

    private func browse() {
        guard browser == nil else { return }
        let parameters = NWParameters()
        parameters.includePeerToPeer = false
        let newBrowser = NWBrowser(for: .bonjourWithTXTRecord(type: Self.serviceType, domain: nil), using: parameters)
        newBrowser.browseResultsChangedHandler = { [weak self] results, _ in
            let addresses: [String] = results.compactMap { result in
                if case .bonjour(let txt) = result.metadata, let ip = txt["ip"], !ip.isEmpty { return ip }
                return nil
            }
            Task { @MainActor in self?.found(addresses) }
        }
        newBrowser.stateUpdateHandler = { [weak self] state in
            if case .failed = state { Task { @MainActor in self?.stopBrowsing() } }
        }
        browser = newBrowser
        newBrowser.start(queue: .main)
    }

    private func stopBrowsing() {
        browser?.cancel()
        browser = nil
    }

    private func found(_ addresses: [String]) {
        guard let first = addresses.first, let url = URL(string: "http://\(first)") else { return }
        stopBrowsing()
        UserDefaults.standard.set(url.absoluteString, forKey: Self.foundKey)
        base = url
        Task { await read() }
    }

    // MARK: - Reading

    private func read() async {
        async let volumeRead = get(Path.volume)
        async let muteRead = get(Path.mute)
        async let modeRead = get(Path.mode)
        async let ambeoRead = get(Path.ambeo)
        async let nightRead = get(Path.night)
        async let nightLevelRead = get(Path.nightLevel)
        async let voiceRead = get(Path.voice)
        let (v, m, p, a) = await (volumeRead, muteRead, modeRead, ambeoRead)
        let (n, nl, vo) = await (nightRead, nightLevelRead, voiceRead)
        guard let volume = v?.int, let muted = m?.bool, let mode = p?.string, let ambeo = a?.bool else {
            // Not answering (other address now?): forget the state, look for it again.
            state = nil
            browse()
            return
        }
        let level = await get(Path.level(mode))?.string ?? "standard"
        state = State(volume: volume, muted: muted, mode: mode, ambeo: ambeo, level: level, night: n?.bool ?? false,
                      nightLevel: nl?.string ?? "soft", voice: vo?.bool ?? false)
    }

    // MARK: - Changing (the state shows the new value at once, a failed change reads the real one back)

    func setVolume(_ percent: Int) {
        guard var next = state else { return }
        next.volume = min(100, max(0, percent))
        state = next
        write(Path.volume, ["type": "i32_", "i32_": next.volume])
    }

    func setMuted(_ on: Bool) {
        guard var next = state else { return }
        next.muted = on
        state = next
        write(Path.mute, ["type": "bool_", "bool_": on])
    }

    func setAmbeo(_ on: Bool) {
        guard var next = state else { return }
        next.ambeo = on
        state = next
        write(Path.ambeo, ["type": "bool_", "bool_": on])
    }

    /// The AMBEO level of the current sound mode.
    func setLevel(_ value: String) {
        guard var next = state else { return }
        next.level = value
        state = next
        write(Path.level(next.mode), ["type": "popcornAmbeoModeLevel", "popcornAmbeoModeLevel": value])
    }

    func setNight(_ on: Bool) {
        guard var next = state else { return }
        next.night = on
        state = next
        write(Path.night, ["type": "bool_", "bool_": on])
    }

    func setNightLevel(_ value: String) {
        guard var next = state else { return }
        next.nightLevel = value
        state = next
        write(Path.nightLevel, ["type": "popcornNightModeLevel", "popcornNightModeLevel": value])
    }

    func setVoice(_ on: Bool) {
        guard var next = state else { return }
        next.voice = on
        state = next
        write(Path.voice, ["type": "bool_", "bool_": on])
    }

    /// A new sound mode brings its own AMBEO level: read back afterwards.
    func setMode(_ value: String) {
        guard var next = state else { return }
        next.mode = value
        state = next
        write(Path.mode, ["type": "popcornAudioPreset", "popcornAudioPreset": value], readAfter: true)
    }

    private func write(_ path: String, _ value: [String: Any], readAfter: Bool = false) {
        guard let json = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
              let text = String(data: json, encoding: .utf8) else { return }
        let previous = writes
        writes = Task { [weak self] in
            await previous?.value
            guard let self else { return }
            let ok = await self.set(path, text)
            if !ok || readAfter { await self.read() }
        }
    }

    // MARK: - HTTP

    /// A typed value as the soundbar sends it ({"type": "i32_", "i32_": 30} and the like).
    private enum Value: Sendable {
        case int(Int), bool(Bool), string(String)

        init?(_ raw: [String: Any]) {
            guard let type = raw["type"] as? String, let value = raw[type] else { return nil }
            switch type {
            case "bool_": guard let b = value as? Bool else { return nil }; self = .bool(b)
            case "i32_", "i64_": guard let n = value as? Int else { return nil }; self = .int(n)
            default: guard let s = value as? String else { return nil }; self = .string(s)
            }
        }
        var int: Int? { if case .int(let n) = self { return n }; return nil }
        var bool: Bool? { if case .bool(let b) = self { return b }; return nil }
        var string: String? { if case .string(let s) = self { return s }; return nil }
    }

    private func url(_ endpoint: String, _ items: [URLQueryItem]) -> URL? {
        guard let base, var parts = URLComponents(url: base.appendingPathComponent("api/\(endpoint)"),
                                                  resolvingAgainstBaseURL: false) else { return nil }
        parts.queryItems = items
        // URLComponents leaves "+" as is; the soundbar would read it as a space.
        parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        return parts.url
    }

    private func fetch(_ url: URL) async -> Any? {
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 3)
        request.httpMethod = "GET"
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])
    }

    private func get(_ path: String) async -> Value? {
        guard let url = url("getData", [URLQueryItem(name: "path", value: path), URLQueryItem(name: "roles", value: "value")]),
              let list = await fetch(url) as? [[String: Any]], let first = list.first else { return nil }
        return Value(first)
    }

    /// `value` = the typed value as JSON text. Success = HTTP 200: `player:volume` answers `true`, settings answer
    /// `{timestamp, value}`; errors are HTTP 500.
    private func set(_ path: String, _ value: String) async -> Bool {
        guard let url = url("setData", [URLQueryItem(name: "path", value: path), URLQueryItem(name: "role", value: "value"),
                                        URLQueryItem(name: "value", value: value)]) else { return false }
        return await fetch(url) != nil
    }
}
