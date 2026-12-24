---
id: swift-security-004
stack: swift
category: security
title: Never put a real secret in a test
statement: In a test target, a variable or constant whose name ends in a secret-like word must not be assigned a literal that looks like a real credential, which means a known key prefix, or 24 or more characters without a space, also behind an HTTP scheme such as Bearer.
rationale: Tests need made-up passwords and tokens, so swift-security-001 leaves test targets alone. A real key pasted into a test is committed to history like any other. This rule looks at the value instead of only the name.
state: active
overridable: false
ignorable: false
scope: full-repo
severity: block
introduced: 2026-12-24
detect:
  method: regex
  pattern: "[A-Za-z0-9_]*([Aa][Pp][Ii]_?[Kk][Ee][Yy]|[Ss][Ee][Cc][Rr][Ee][Tt]|[Tt][Oo][Kk][Ee][Nn]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd]|[Pp][Aa][Ss][Ss][Ww][Dd])[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"(([Bb]earer|[Bb]asic|[Tt]oken)[[:space:]]+)?(((sk|pk|rk)_(live|test)_|sk-|AIza|AKIA|ASIA|gh[a-z]_|github_pat_|glpat-|xox[a-z]-|npm_|hf_|shp[a-z][a-z]_|whsec_|SG\\.|ya29\\.|eyJ|[0-9]{8,10}:)[^\"\\]|([^\"[:space:]\\]|\\\\[^(]){24,}\")"
  file_glob: "**/*Tests/**/*.swift"
  exclude_pattern: "^[[:space:]]*//|^[[:space:]]*(([a-z]+[[:space:]]+)?static[[:space:]]+let|case)[[:space:]]+[A-Za-z]+[[:space:]]*(:[[:space:]]*[Ss][Tt][Rr][Ii][Nn][Gg][[:space:]]*)?=[[:space:]]*\"([a-z][A-Za-z]*\\.){1,2}([a-z][A-Za-z]*([Pp]assword|[Tt]oken|[Ss]ecret|[Aa]piKey)|password|token|secret|apiKey)\"[^\"]*$"
  fragment_safe: true
examples:
  good:
    - "draft.password = \"Abcde1f\""
    - "let token = \"AbCdEfGhIjKlMnOpQrSt_-\""
    - "let token = try keychain.read(.authToken)"
  bad:
    - "let apiKey = \"sk_test_51H8xQ\""
    - "let clientSecret = \"9f86d081884c7d659a2feaa0c55ad015\""
    - "let accessToken = \"glpat-abcdefghijklmnopqrst\""
fix: Use a short made-up value, or read the credential from the environment of the test run. Rotate any secret that was ever committed.
tags: [security, secrets, testing]
---

## Why

`swift-security-001` judges the name, which is right for app code. In a test, `password = "Abcde1f"` is the input of the test, and a rule that can't be overridden must not block it. This rule covers the same names in directories that end in `Tests`, and asks whether the value could be real: a prefix used by a known provider, a signed token, or 24 or more characters without a space. `Bearer`, `Basic` and `Token` in front of the value are skipped. An accessibility identifier in a `static let` or an enum `case` is left alone, as in `swift-security-001`.

A short real password in a test is not caught. That is the price of allowing made-up ones. The directory name is all that marks a test target, so a production directory that ends in `Tests` gets this weaker check too. Give it another name.

## Examples

```swift
// Good
draft.password = "Abcde1f"

// Bad
let apiKey = "sk_test_51H8xQ"
```
