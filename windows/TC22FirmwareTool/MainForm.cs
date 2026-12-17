using System.Diagnostics;
using System.Text.Json;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace TC22FirmwareTool;

internal sealed class MainForm : Form
{
    private const int EditorPort = 8765;
    private readonly WebView2 _webView = new() { Dock = DockStyle.Fill };
    private readonly Label _nativeStatus = new()
    {
        Dock = DockStyle.Fill,
        Text = "Starting…",
        TextAlign = ContentAlignment.MiddleCenter,
        ForeColor = Color.FromArgb(191, 204, 215),
        BackColor = Color.FromArgb(17, 21, 26),
        Font = new Font("Segoe UI", 11),
    };
    private readonly EditorServer _server;
    private readonly CancellationTokenSource _closing = new();
    private readonly Uri _editorUri = new($"http://127.0.0.1:{EditorPort}/");
    private string _status = "Starting…";
    private bool _loadingPageReady;
    private string? _pendingFile;  // a theme or firmware file opened from Explorer, waiting for the editor page

    public MainForm(string projectDirectory, string? file = null)
    {
        _pendingFile = file;
        var webViewData = WebViewUserDataFolder(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData));
        Directory.CreateDirectory(webViewData);
        _webView.CreationProperties = new CoreWebView2CreationProperties
        {
            UserDataFolder = webViewData,
        };

        Text = "Unofficial TC22 Firmware Tool";
        using (var icon = typeof(MainForm).Assembly.GetManifestResourceStream("tc22-firmware-tool.ico"))
        {
            if (icon is not null)
            {
                Icon = new Icon(icon);
            }
        }
        Width = 1180;
        Height = 900;
        MinimumSize = new Size(800, 640);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(17, 21, 26);

        _server = new EditorServer(projectDirectory, EditorPort);
        _server.StatusChanged += status =>
        {
            if (!IsDisposed && IsHandleCreated)
            {
                BeginInvoke(() => SetStatus(status));
            }
        };

        Controls.Add(_webView);
        Controls.Add(_nativeStatus);
        _nativeStatus.BringToFront();
        Shown += async (_, _) =>
        {
            _ = ThemeFiles.ListenAsync(path => BeginInvoke(() => OpenFile(path)), _closing.Token);
            await StartAsync();
        };
        FormClosing += (_, _) =>
        {
            _closing.Cancel();
            _server.Dispose();
        };
    }

    internal static string WebViewUserDataFolder(string localAppData)
    {
        if (string.IsNullOrWhiteSpace(localAppData))
        {
            throw new InvalidOperationException(
                "Windows did not provide a Local App Data folder.");
        }

        return Path.Combine(localAppData, "TC22 Firmware Tool", "WebView2");
    }

    private async Task StartAsync()
    {
        try
        {
            await _webView.EnsureCoreWebView2Async();
            ConfigureWebView();
            _webView.BringToFront();
            _webView.NavigationCompleted += LoadingNavigationCompleted;
            _webView.NavigateToString(LoadingPage);

            var readyUri = await _server.StartAsync(_closing.Token);
            _webView.CoreWebView2.Navigate(readyUri.AbsoluteUri);
        }
        catch (OperationCanceledException) when (_closing.IsCancellationRequested)
        {
        }
        catch (Exception error)
        {
            ShowError("Couldn't start the editor", error.Message);
        }
    }

    // Another launch (a file double-clicked while the app is open) passed its file here.
    private void OpenFile(string path)
    {
        if (WindowState == FormWindowState.Minimized)
        {
            WindowState = FormWindowState.Normal;
        }
        Activate();
        if (path.Length > 0)
        {
            _pendingFile = path;
            _ = DeliverFileAsync();
        }
    }

    // The page takes it from here (tc22OpenFile in tc22_editor.html). While the editor is
    // still starting it answers false, and the file is offered again shortly, for up to 30 s.
    private async Task DeliverFileAsync()
    {
        var core = _webView.CoreWebView2;
        if (_pendingFile is not { } path || core is null ||
            !Uri.TryCreate(core.Source, UriKind.Absolute, out var source) ||
            !NavigationPolicy.IsInternal(source, _editorUri))
        {
            return;
        }

        _pendingFile = null;
        byte[] data;
        try
        {
            if (new FileInfo(path).Length > 20 * 1024 * 1024)
            {
                throw new IOException("It's too large.");
            }
            data = await File.ReadAllBytesAsync(path);
        }
        catch (Exception error)
        {
            MessageBox.Show(this, error.Message, $"Couldn't open {Path.GetFileName(path)}",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return;
        }

        try
        {
            var script = $"window.tc22OpenFile({JsonSerializer.Serialize(Path.GetFileName(path))}, \"{Convert.ToBase64String(data)}\")";
            for (var tries = 0; tries < 60 && !_closing.IsCancellationRequested; tries++)
            {
                if (await core.ExecuteScriptAsync(script) == "true")
                {
                    return;
                }
                await Task.Delay(500, _closing.Token);
            }
        }
        catch (Exception) when (_closing.IsCancellationRequested)
        {
        }
    }

    private void ConfigureWebView()
    {
        var core = _webView.CoreWebView2;
        core.NavigationCompleted += async (_, args) =>
        {
            if (args.IsSuccess)
            {
                await DeliverFileAsync();
            }
        };
        core.Settings.AreDevToolsEnabled = false;
        core.Settings.AreDefaultContextMenusEnabled = true;
        core.Settings.IsStatusBarEnabled = false;
        core.Settings.IsZoomControlEnabled = true;

        core.NavigationStarting += (_, args) =>
        {
            if (!Uri.TryCreate(args.Uri, UriKind.Absolute, out var uri) ||
                NavigationPolicy.IsInternal(uri, _editorUri) ||
                uri.Scheme == "about")
            {
                return;
            }

            args.Cancel = true;
            OpenExternal(uri);
        };

        core.NewWindowRequested += (_, args) =>
        {
            args.Handled = true;
            if (Uri.TryCreate(args.Uri, UriKind.Absolute, out var uri))
            {
                if (NavigationPolicy.IsInternal(uri, _editorUri))
                {
                    core.Navigate(uri.AbsoluteUri);
                }
                else
                {
                    OpenExternal(uri);
                }
            }
        };

        core.PermissionRequested += (_, args) =>
        {
            args.State = CoreWebView2PermissionState.Deny;
            args.Handled = true;
        };

        core.DownloadStarting += (_, args) =>
        {
            var theme = ThemeFiles.IsTheme(args.ResultFilePath);
            using var dialog = new SaveFileDialog
            {
                FileName = Path.GetFileName(args.ResultFilePath),
                Filter = theme
                    ? "Theme share image (*.png)|*.png|All files (*.*)|*.*"
                    : "Geeboon firmware (*.gbn)|*.gbn|All files (*.*)|*.*",
                OverwritePrompt = true,
                AddExtension = true,
                DefaultExt = theme ? "png" : "gbn",
            };
            if (dialog.ShowDialog(this) == DialogResult.OK)
            {
                args.ResultFilePath = dialog.FileName;
            }
            else
            {
                args.Cancel = true;
            }
            args.Handled = true;
        };
    }

    private async void LoadingNavigationCompleted(
        object? sender,
        CoreWebView2NavigationCompletedEventArgs args)
    {
        if (_webView.Source?.Scheme != "about")
        {
            return;
        }

        _loadingPageReady = true;
        await ApplyStatusAsync();
    }

    private void OpenExternal(Uri uri)
    {
        if (!NavigationPolicy.CanOpenExternally(uri))
        {
            return;
        }

        try
        {
            Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
        }
        catch (Exception error)
        {
            MessageBox.Show(
                this,
                error.Message,
                "Couldn't open the link",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error);
        }
    }

    private async void SetStatus(string status)
    {
        _status = status;
        _nativeStatus.Text = status;
        if (_loadingPageReady)
        {
            await ApplyStatusAsync();
        }
    }

    private async Task ApplyStatusAsync()
    {
        try
        {
            await _webView.CoreWebView2.ExecuteScriptAsync(
                $"setStatus({JsonSerializer.Serialize(_status)})");
        }
        catch (InvalidOperationException) when (_closing.IsCancellationRequested)
        {
        }
    }

    private void ShowError(string title, string detail)
    {
        _nativeStatus.Text = $"{title}\n\n{detail}";
        _nativeStatus.BringToFront();
    }

    private const string LoadingPage = """
        <!doctype html>
        <meta charset="utf-8">
        <title>Unofficial TC22 Firmware Tool</title>
        <style>
          :root { color-scheme: dark; font:16px "Segoe UI", system-ui; background:#11151a; color:#eef3f8; }
          body { margin:0; }
          .loading { position:fixed; inset:0; display:flex; flex-direction:column; align-items:center;
                     justify-content:center; gap:18px; color:#bfccd7; font-size:15px; }
          .spinner { width:48px; height:48px; border:4px solid rgb(255 255 255 / 25%);
                     border-top-color:#fff; border-radius:50%; animation:spin .8s linear infinite; }
          @keyframes spin { to { transform:rotate(360deg); } }
        </style>
        <div class="loading" role="status"><div class="spinner"></div><span id="text">Starting…</span></div>
        <script>function setStatus(text) { document.getElementById("text").textContent = text; }</script>
        """;
}
