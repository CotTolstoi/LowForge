using TextToolsApp;

static void Equal(int expected, int actual, string label)
{
    if (expected != actual) throw new Exception($"{label}: expected {expected}, got {actual}");
}

Equal(0, TextTools.CountWords(null), "null words");
Equal(0, TextTools.CountWords(" \t\r\n "), "empty words");
Equal(4, TextTools.CountWords("one\ttwo\nтри  four"), "unicode whitespace words");
Equal(0, TextTools.CountLines(null), "null lines");
Equal(1, TextTools.CountLines("one"), "single line");
Equal(2, TextTools.CountLines("one\r\ntwo\r"), "mixed line endings and trailing separator");
Console.WriteLine("dotnet-client acceptance checks passed");
