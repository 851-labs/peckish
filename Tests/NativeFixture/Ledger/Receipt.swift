public struct Receipt: Sendable {
  public let text: String
  public init() { text = "made by " + Signature.name() }
}
