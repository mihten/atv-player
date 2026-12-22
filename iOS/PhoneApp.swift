import Combine
import SwiftUI

/// iPhone app: plays its OWN server queue (the Apple TV app has a separate one); library, playlists and
/// the server are shared.
@main
struct PhoneApp: App {
    @UIApplicationDelegateAdaptor(PhoneAppDelegate.self) private var appDelegate
    @StateObject private var locator = ServerLocator()
    @StateObject private var connection = ServerConnection()
    @StateObject private var engine = PlayerEngine()
    @StateObject private var library = LibraryStore()
    @StateObject private var artwork = ArtworkStore()
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            Group {
                if locator.url != nil {
                    PhoneRootView()
                } else {
                    ServerSearchView()
                }
            }
            .modifier(PhoneAppearance())
            .themeRoot()
            .environmentObject(locator)
            .environmentObject(connection)
            .environmentObject(engine)
            .environmentObject(library)
            .environmentObject(artwork)
            .onAppear {
                engine.connection = connection
                connection.engine = engine
                OrientationLock.shared.log = { [weak engine] in engine?.diag($0) }
                StreamRelay.shared.start { [weak engine] message in
                    Task { @MainActor in engine?.relayLog(message) }
                }
                connection.onUnreachable = { [weak locator] in locator?.serverUnreachable() }
                OfflineStore.shared.attach(connection)
                if locator.url != nil { connection.start() }
            }
            .onChange(of: connection.autoVersion) {
                Task { await library.refreshLoved() }
            }
            .onChange(of: locator.url) { _, url in
                guard url != nil else { return }
                connection.restart()
                library.reset()
                engine.streamChanged()
            }
            // Server -> No server / Offline is handled above (new url). Back to the server stops the local queue;
            // No server <-> Offline keeps the url: other items and another queue file, so the local queue starts again.
            .onChange(of: locator.libraryMode) { old, new in
                if new == .server {
                    connection.stopLocal()
                    engine.unload()
                } else {
                    if old != .server {
                        engine.unload()
                        connection.restart()
                    }
                    Task {  // after the url change above: the new mode's items
                        library.reset()
                        await library.load(force: true)
                    }
                }
                OfflineStore.shared.modeChanged()
                // Server and no-server item ids overlap: drop covers, lyrics and keyframes cached by id.
                artwork.reset()
                LyricsStore.shared.reset()
                KeyframeStore.shared.reset()
                let store = artwork, player = engine
                Task { store.follow(player.current) }  // after this update, when the new mode's item is loaded
            }
            .onChange(of: scenePhase) { _, phase in
                switch phase {
                case .background: engine.appDidEnterBackground()
                case .active:
                    StreamRelay.shared.verify("app active")  // the socket may be gone after a long suspension
                    engine.appDidBecomeActive()
                    if locator.url != nil { connection.resume() }
                    locator.checkReachable()
                default: break
                }
            }
        }
    }
}

/// The whole library (/api/library, ~2,000 rows) for search and for naming queue entries.
@MainActor
final class LibraryStore: ObservableObject {
    @Published private(set) var items: [MediaItem] = []
    @Published private(set) var byID: [Int: MediaItem] = [:]
    @Published private(set) var errorText: String?
    /// Items with a ♥: /api/collection/loved after every load and every change (PhoneApp, autoVersion).
    /// nil = not known yet (the rows' own flag counts).
    @Published private(set) var lovedIDs: Set<Int>?
    private var loading = false
    /// A forced reload was asked for while loading: load once more afterwards.
    private var reloadPending = false
    private var localWatch: AnyCancellable?
    private var offlineWatch: AnyCancellable?

    init() {
        // No-server mode: the on-device library changed (scan, tags read, reset).
        localWatch = LocalLibrary.shared.$version.dropFirst().sink { [weak self] _ in
            guard Config.localMode, !Config.offlineMode else { return }
            Task { @MainActor in await self?.load(force: true) }
        }
        // Offline: a download finished or a list changed.
        offlineWatch = OfflineStore.shared.$version.dropFirst().sink { [weak self] _ in
            guard Config.offlineMode else { return }
            Task { @MainActor in await self?.load(force: true) }
        }
    }

    func load(force: Bool = false) async {
        if loading {
            if force { reloadPending = true }
            return
        }
        guard force || items.isEmpty else { return }
        loading = true
        defer { loading = false }
        repeat {
            reloadPending = false
            do {
                let list: [MediaItem]
                if Config.offlineMode {
                    list = OfflineStore.shared.items  // downloads: audio only, one version each
                } else if Config.localMode {
                    list = LocalLibrary.shared.items  // already linked (VersionLinks) and marked (♥)
                } else {
                    let (data, _) = try await Net.data(from: .api("api/library"))
                    // Song <-> video links for the menus (the server's own rules; summaries carry only the count)
                    list = VersionLinks.attach(try JSONDecoder.server().decode(ItemList.self, from: data).items)
                }
                items = list
                byID = Dictionary(list.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
                lovedIDs = Set(list.filter { $0.loved == true }.map(\.id))
                errorText = nil
                await refreshLoved()  // the library rows leave out hidden duplicates; the Loved list keeps them
            } catch {
                errorText = error.localizedDescription
            }
        } while reloadPending
    }

    func reset() {
        items = []
        byID = [:]
        lovedIDs = nil
    }

    /// The heart is per version group: the item or any of its versions is in the Loved list.
    func isLoved(_ item: MediaItem) -> Bool {
        guard let lovedIDs else { return item.loved == true }
        return group(item.id, item.versions).contains { lovedIDs.contains($0) }
    }

    /// Shown at once; the queue owner's answer (refreshLoved) confirms it. Off clears the whole group (like the server).
    func markLoved(_ id: Int, _ on: Bool) {
        var ids = lovedIDs ?? []
        if on { ids.insert(id) } else { ids.subtract(group(id, nil)) }
        lovedIDs = ids
    }

    /// MediaItem.versionGroup: the versions and the item itself.
    private func group(_ id: Int, _ versions: [MediaVersion]?) -> [Int] {
        let ids = (versions ?? byID[id]?.versions)?.map(\.id) ?? []
        return ids.contains(id) ? ids : ids + [id]
    }

    /// A ♥ changed somewhere (this phone, the web remote, the Apple TV): the server's list of loved items.
    func refreshLoved() async {
        guard let (data, response) = try? await Net.data(from: .api("api/collection/loved")),
              ((response as? HTTPURLResponse)?.statusCode ?? 200) == 200,
              let list = try? JSONDecoder.server().decode(ItemList.self, from: data) else { return }
        lovedIDs = Set(list.items.map(\.id))
    }

    func search(_ text: String) -> [MediaItem] {
        let words = text.lowercased().split(separator: " ").map(String.init)
        guard !words.isEmpty else { return [] }
        return items.filter { item in
            let haystack = [item.title, item.artist ?? "", item.album ?? "", item.folder ?? ""]
                .joined(separator: " ").lowercased()
            return words.allSatisfy { haystack.contains($0) }
        }
    }
}

/// Themed looks are dark by design; Classic follows the system setting as before.
private struct PhoneAppearance: ViewModifier {
    @Environment(\.appTheme) private var theme

    func body(content: Content) -> some View {
        content.preferredColorScheme(theme.isClassic ? nil : .dark)
    }
}
