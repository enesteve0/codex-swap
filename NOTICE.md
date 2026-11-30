# Notices

Codex Swap is an independent project that brings
[Claude Swap](https://github.com/realiti4/claude-swap) to the Codex CLI. Much
of it is ported to Python from Claude Swap 1.2.0, an MIT open-source project:
the command line and its help, the dashboard's look and keys, the auto-switch
engine, the usage store and poll policy, settings, export and import,
`upgrade`, and the macOS menu bar with its LaunchAgent and wrapper app. The
ported modules say so, and the changes made for Codex are listed in
[docs/PYTHON-PORT.md](docs/PYTHON-PORT.md). The test suite also compares some
of Codex Swap's output with what Claude Swap's own functions return
(`tests/data`). Claude Swap's license applies to the ported code:

```text
MIT License

Copyright (c) 2026 Onur Cetinkol

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

Codex Swap shares the account pool of
[codex-multi-auth](https://github.com/ndycode/codex-multi-auth), an MIT
open-source project. To stay compatible with it, Codex Swap's pool storage,
sign-in, token refresh, and routing rules are ported to Python from
codex-multi-auth 2.26.2. No codex-multi-auth code ships in the package; the
test suite installs that release in `compat/` only to check compatibility.
codex-multi-auth's license applies to the ported logic:

```text
MIT License

Copyright (c) 2026 ndycode

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

Codex and ChatGPT are products of OpenAI, and Claude is a product of
Anthropic. This project is independent of and is not affiliated with OpenAI,
Anthropic, or the authors of Claude Swap and codex-multi-auth.
