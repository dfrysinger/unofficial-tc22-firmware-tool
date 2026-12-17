using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using TC22FirmwareTool;
using Xunit;

namespace TC22FirmwareTool.Tests;

public sealed class WrapperTests
{
    [Fact]
    public void NavigationPolicyAllowsOnlyTheEditorOrigin()
    {
        var editor = new Uri("http://127.0.0.1:8765/");

        Assert.True(NavigationPolicy.IsInternal(
            new Uri("http://127.0.0.1:8765/status"), editor));
        Assert.False(NavigationPolicy.IsInternal(
            new Uri("http://127.0.0.1:9000/"), editor));
        Assert.False(NavigationPolicy.IsInternal(
            new Uri("https://127.0.0.1:8765/"), editor));
        Assert.True(NavigationPolicy.CanOpenExternally(
            new Uri("https://geeboon.com/")));
        Assert.False(NavigationPolicy.CanOpenExternally(
            new Uri("file:///C:/Windows/win.ini")));
    }

    [Fact]
    public void ProjectLocatorFindsAProjectFromThePublishedAppFolder()
    {
        using var directory = new TemporaryDirectory();
        File.WriteAllText(Path.Combine(directory.Path, "tc22_editor.py"), "");
        File.WriteAllText(Path.Combine(directory.Path, "start-editor.cmd"), "");
        var app = Directory.CreateDirectory(Path.Combine(
            directory.Path,
            "Unofficial TC22 Firmware Tool"));

        Assert.Equal(directory.Path, ProjectLocator.Find(app.FullName));
    }

    [Fact]
    public void ProjectLocatorFindsReleaseSupportBesideTheApp()
    {
        using var directory = new TemporaryDirectory();
        var support = Directory.CreateDirectory(Path.Combine(directory.Path, "Support"));
        File.WriteAllText(Path.Combine(support.FullName, "tc22_editor.py"), "");
        File.WriteAllText(Path.Combine(support.FullName, "start-editor.cmd"), "");

        Assert.Equal(support.FullName, ProjectLocator.Find(directory.Path));
    }

    [Fact]
    public void EditorCommandIsHiddenAndDisablesTheBrowser()
    {
        using var directory = new TemporaryDirectory();
        var launcher = Path.Combine(directory.Path, "start-editor.cmd");
        File.WriteAllText(launcher, "@exit /b 0");

        var startInfo = EditorServer.CreateStartInfo(directory.Path, 8123);

        Assert.True(startInfo.CreateNoWindow);
        Assert.False(startInfo.UseShellExecute);
        Assert.True(startInfo.RedirectStandardOutput);
        Assert.Contains("--port 8123 --no-browser", startInfo.Arguments);
        Assert.Contains("--wrapper-token test-wrapper-token", startInfo.Arguments);
    }

    [Fact]
    public void ShareImagesAndFirmwareOpenWithThisAppForTheCurrentUser()
    {
        var exe = @"C:\Apps\TC22\Unofficial TC22 Firmware Tool.exe";
        var entries = ThemeFiles.RegistryEntries(exe);

        Assert.Contains(
            (@"TC22FirmwareTool.Theme\shell\open\command", "", $"\"{exe}\" \"%1\"", true),
            entries);
        // .gbn becomes ours only if nothing else has it; share images (.png), .zip and .bin
        // only get "Open with".
        Assert.Contains((@".png\OpenWithProgids", "TC22FirmwareTool.Theme", "", true), entries);
        Assert.DoesNotContain(entries, entry => entry.Key == ".png" || entry.Key == ".tc22theme");
        Assert.Contains((".gbn", "", "TC22FirmwareTool.Firmware", false), entries);
        Assert.Contains((@".zip\OpenWithProgids", "TC22FirmwareTool.Firmware", "", true), entries);
        Assert.DoesNotContain(entries, entry => entry.Key == ".zip" || entry.Key == ".bin");
        Assert.True(ThemeFiles.IsTheme(@"C:\Users\me\Downloads\My TC22 theme.PNG"));
        Assert.False(ThemeFiles.IsTheme(@"C:\Users\me\Downloads\HC24_TC22_1.31.zip"));
        Assert.True(ThemeFiles.CanOpen(@"C:\Users\me\Downloads\HC24_TC22_1.31.zip"));
        Assert.False(ThemeFiles.CanOpen(@"C:\Users\me\Downloads\notes.txt"));
    }

    [Fact]
    public void WebViewDataUsesTheProvidedLocalAppDataRoot()
    {
        var root = Path.Combine("C:", "Users", "fixture", "AppData", "Local");

        Assert.Equal(
            Path.Combine(root, "TC22 Firmware Tool", "WebView2"),
            MainForm.WebViewUserDataFolder(root));
        Assert.Throws<InvalidOperationException>(
            () => MainForm.WebViewUserDataFolder(""));
    }

    [Fact]
    public async Task EditorServerWaitsForARealHttpResponseAndStopsTheProcessTree()
    {
        using var directory = new TemporaryDirectory();
        var port = FreePort();
        var pidFile = Path.Combine(directory.Path, "pids.txt");
        var script = Path.Combine(directory.Path, "fixture.py");
        File.WriteAllText(script, """
            import http.server, os, pathlib, subprocess, sys
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            pathlib.Path(sys.argv[2]).write_text(f"{os.getpid()},{child.pid}")
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = b"<title>fixture ready</title>"
                    self.send_response(200)
                    self.send_header("X-TC22-Wrapper-Token", sys.argv[3])
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def log_message(self, format, *args):
                    pass
            http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
            """);

        var startInfo = PythonStartInfo(script, port.ToString(), pidFile, "fixture-token");
        var server = new EditorServer(
            startInfo,
            new Uri($"http://127.0.0.1:{port}/"),
            "<title>fixture ready</title>",
            TimeSpan.FromSeconds(15),
            "fixture-token");

        var uri = await server.StartAsync(CancellationToken.None);
        Assert.Equal(port, uri.Port);
        Assert.True(File.Exists(pidFile));
        var pids = File.ReadAllText(pidFile).Split(',').Select(int.Parse).ToArray();

        server.Dispose();

        Assert.True(await WaitForExit(pids[0]));
        Assert.True(await WaitForExit(pids[1]));
    }

    [Fact]
    public async Task EditorServerRejectsAnUnrelatedPageOnTheExpectedPort()
    {
        using var directory = new TemporaryDirectory();
        var port = FreePort();
        var script = Path.Combine(directory.Path, "unrelated.py");
        File.WriteAllText(script, """
            import http.server, sys
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = b"<title>fixture ready</title>"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def log_message(self, format, *args):
                    pass
            http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
            """);
        var startInfo = PythonStartInfo(script, port.ToString());
        using var server = new EditorServer(
            startInfo,
            new Uri($"http://127.0.0.1:{port}/"),
            "<title>fixture ready</title>",
            TimeSpan.FromSeconds(1),
            "missing-token");

        await Assert.ThrowsAsync<TimeoutException>(
            () => server.StartAsync(CancellationToken.None));
    }

    [Fact]
    public async Task EditorServerReportsCapturedStartupFailure()
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = Environment.GetEnvironmentVariable("ComSpec") ?? "cmd.exe",
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        startInfo.ArgumentList.Add("/d");
        startInfo.ArgumentList.Add("/c");
        startInfo.ArgumentList.Add("echo fixture failed 1>&2 & exit /b 7");
        using var server = new EditorServer(
            startInfo,
            new Uri($"http://127.0.0.1:{FreePort()}/"),
            "never ready",
            TimeSpan.FromSeconds(5));

        var error = await Assert.ThrowsAsync<InvalidOperationException>(
            () => server.StartAsync(CancellationToken.None));

        Assert.Contains("exit code 7", error.Message);
        Assert.Contains("fixture failed", error.Message);
    }

    private static ProcessStartInfo PythonStartInfo(params string[] arguments)
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = "python",
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        foreach (var argument in arguments)
        {
            startInfo.ArgumentList.Add(argument);
        }
        return startInfo;
    }

    private static int FreePort()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        return ((IPEndPoint)listener.LocalEndpoint).Port;
    }

    private static async Task<bool> WaitForExit(int processId)
    {
        for (var attempt = 0; attempt < 50; attempt++)
        {
            try
            {
                using var process = Process.GetProcessById(processId);
                if (process.HasExited)
                {
                    return true;
                }
            }
            catch (ArgumentException)
            {
                return true;
            }

            await Task.Delay(100);
        }
        return false;
    }

    private sealed class TemporaryDirectory : IDisposable
    {
        public TemporaryDirectory()
        {
            Path = System.IO.Path.Combine(
                System.IO.Path.GetTempPath(),
                $"tc22-wrapper-{Guid.NewGuid():N}");
            Directory.CreateDirectory(Path);
        }

        public string Path { get; }

        public void Dispose() => Directory.Delete(Path, recursive: true);
    }
}
