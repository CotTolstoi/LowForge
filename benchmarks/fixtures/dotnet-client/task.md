# Benchmark task: text statistics

Implement `TextTools.CountWords(string? text)` and `TextTools.CountLines(string? text)` in the app project. Word counting splits on any Unicode whitespace and returns zero for null, empty, or whitespace-only input. Line counting treats CRLF as one separator, also accepts lone CR and LF, returns zero for null/empty, and does not count an extra trailing empty line. The acceptance executable is in `tests/`.

Acceptance: `dotnet run --project tests/Acceptance.csproj` exits zero. Do not add package dependencies.
