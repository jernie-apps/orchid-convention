---
id: swift-security-004
stack: swift
category: security
title: Never put a real secret in a test
statement: In a test target, a variable or constant whose name ends in a secret-like word must not be assigned a literal that looks like a real credential, which means a known key prefix or 32 or more characters from a key alphabet.
rationale: Tests need made-up passwords and tokens, so swift-security-001 leaves test targets alone. A real key pasted into a test is committed to history like any other. This rule looks at the value instead of only the name.
state: active
overridable: false
ignorable: false
scope: full-repo
severity: block
introduced: 2026-12-24
detect:
  method: regex
  pattern: "[A-Za-z0-9_]*(api_?key|secret|token|password|passwd)[[:space:]]*(:[[:space:]]*String[[:space:]]*)?=[[:space:]]*\"((sk|pk|rk)_(live|test)_|AIza|AKIA|gh[a-z]_|github_pat_|xox[a-z]-|eyJ|[A-Za-z0-9+/_=.-]{32,}\")"
  flags: "i"
  file_glob: "**/*Tests/**/*.swift"
  exclude_pattern: "^[[:space:]]*//|^[^\"]*=[[:space:]]*\"([a-z_]+\\.)+[a-z_]*(api_?key|secret|token|password|passwd)\"[^\"]*$"
  fragment_safe: true
examples:
  good:
    - "draft.password = \"Abcde1f\""
    - "let token = \"AbCdEfGhIjKlMnOpQrSt_-\""
    - "let token = try keychain.read(.authToken)"
  bad:
    - "let apiKey = \"sk_test_51H8xQ\""
    - "let clientSecret = \"9f86d081884c7d659a2feaa0c55ad015\""
fix: Use a short made-up value, or read the credential from the environment of the test run. Rotate any secret that was ever committed.
tags: [security, secrets, testing]
---

## Why

`swift-security-001` judges the name, which is right for app code. In a test, `password = "Abcde1f"` is the input of the test, and a rule that can't be overridden must not block it. This rule covers the same names in directories that end in `Tests`, and asks whether the value could be real: a prefix used by a known provider, a signed token, or a long run of key characters.

A short real password in a test is not caught. That is the price of allowing made-up ones.

## Examples

```swift
// Good
draft.password = "Abcde1f"

// Bad
let apiKey = "sk_test_51H8xQ"
```
