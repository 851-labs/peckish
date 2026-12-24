import Foundation

/// One machine reservation covers the whole check. Each node is scheduled
/// exactly once after its dependencies. Only independent tasks may overlap,
/// and a failed prerequisite prevents publication. No task takes more tickets.
final class TaskGraph {
  typealias Action = () throws -> Int32
  // The main thread builds the graph before starting the queue. Every node
  // owns its closure. Mutable build state travels along dependency edges.
  // The only state shared across branches is the lock-protected error slot.
  private final class State: @unchecked Sendable {
    private let lock = NSLock()
    private var result: Result<Int32, Error>?
    var failure: Result<Int32, Error>? { lock.withLock { result } }
    func fail(_ error: Result<Int32, Error>) {
      lock.withLock { if result == nil { result = error } }
    }
  }
  private final class Node: Operation, @unchecked Sendable {
    let label: String
    let action: Action
    let state: State
    init(_ name: String, state: State, action: @escaping Action) {
      self.label = name
      self.action = action
      self.state = state
    }
    override func main() {
      guard state.failure == nil && !isCancelled else { return }
      let start = timeMS()
      var code: Int32 = 2
      do {
        try requireActiveBuild()
        code = try action()
        if code != 0 { state.fail(.success(code)) }
      } catch { state.fail(.failure(error)) }
      note("[peckish] Task · \(label) · start \(start) ms · end \(timeMS()) ms · exit \(code)")
    }
  }
  private var tasks = [String: Node]()
  private let state = State()
  // Dependencies must already exist. This prevents cycles by construction.
  func add(_ name: String, after: [String] = [], _ body: @escaping Action) throws {
    guard tasks[name] == nil else { throw Failure("Duplicate task \(name).") }
    let task = Node(name, state: state, action: body)
    for edge in after {
      guard let dep = tasks[edge] else { throw Failure("Missing prerequisite \(edge).") }
      task.addDependency(dep)
    }
    tasks[name] = task
  }
  func run(parallelism: Int) throws -> Int32 {
    let queue = OperationQueue()
    queue.maxConcurrentOperationCount = max(1, parallelism)
    queue.qualityOfService = .userInitiated
    queue.addOperations(Array(tasks.values), waitUntilFinished: true)
    if let failed = state.failure { return try failed.get() }
    try requireActiveBuild()
    return 0
  }
}
