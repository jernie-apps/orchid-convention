---
id: swift-security-001
stack: swift
category: security
title: Never hardcode a secret in source
statement: A variable or constant whose name ends in a secret-like word (apiKey, secret, token, password, passwd) must not be assigned a non-empty string literal.
rationale: A literal secret is committed to history for good and shipped inside the binary, where strings are trivially extracted. No repo may vote this rule down, and the guard never offers a human prompt to wave one through.
state: active
overridable: false
ignorable: false
scope: full-repo
severity: block
introduced: 2026-10-25
detect:
  method: regex
  pattern: "[A-Za-z0-9_]*([Aa][Pp][Ii]_?[Kk][Ee][Yy]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Tt][Oo][Kk][Ee][Nn]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Pp][Aa][Ss][Ss][Ww][Dd])[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"[^\"]+\""
  file_glob: "**/*.swift"
  exclude_glob: "**/{Mock,Mocks,*Tests}/**"
  exclude_pattern: "^[[:space:]]*//|(^|[^A-Za-z0-9_])case[[:space:]]|^[[:space:]]*(([a-z]+[[:space:]]+)?static[[:space:]]+let[[:space:]]+)[A-Za-z]+[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"([a-z][A-Za-z]*\\.){1,2}([a-z][A-Za-z]*([Pp]assword|[Tt]oken|[Ss]ecret|[Aa]piKey)|password|token|secret|apiKey)\"[^\"]*$|^[[:space:]]*(([a-z]+[[:space:]]+)?static[[:space:]]+let[[:space:]]+)(token[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"token\"|apiKey[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"(apiKey|api_key)\")[^\"]*$"
  fragment_safe: true
examples:
  good:
    - "let apiKey = Bundle.main.object(forInfoDictionaryKey: \"API_KEY\") as? String"
    - "let token = try keychain.read(.authToken)"
    - "if token == \"\" { return }"
    - "case password = \"^.{8,}$\""
    - "static let loginPassword = \"auth.login.password\""
  bad:
    - "let apiKey = \"sk_live_51H8xQ\""
    - "static let authToken: String = \"eyJhbGciOi\""
    - "private let clientSecret = \"s3cr3t\""
    - "let password = \"token\""
fix: Read the value from the Keychain, a build-time configuration that is not committed, or a secrets service. Rotate any secret that was ever committed.
tags: [security, secrets]
---

## Why

`overridable: false` and `scope: full-repo`: the rule is not grandfathered, cannot be overridden in `.orchid/conventions/swift.md`, and is never escalated by the guard's two-strike prompt.

Four exclusions keep the false-positive rate down, because a non-overridable rule that cries wolf teaches people to ignore the blocking tier:

- `**/Mock/**` and `**/Mocks/**`: a fake credential in a test double is the point of the file.
- Test targets, which means directories that end in `Tests`: `password = "Abcde1f"` is the input of a test. `swift-security-004` looks for real credentials there.
- Identifiers in a `static let`, as the only literal on the line. `static let loginPassword = "auth.login.password"` is an accessibility identifier: two or three dotted words that each start in lower case, have no digits and end in a secret-like word. `static let token = "token"` is a field name: the value repeats the name. A `let` or an assignment with the same value is still denied, because there it could be the secret itself.
- Comment lines and `case` raw values: `case password = "^.{8,}$"` is a validation pattern, not a password.

A commented-out credential is still a committed credential. The exclusion means a write-time guard cannot usefully block a comment; the remedy for a leaked secret is rotation.

## Examples

```swift
// Good
let apiKey = Bundle.main.object(forInfoDictionaryKey: "API_KEY") as? String

// Bad
let apiKey = "sk_live_51H8xQ"
```
