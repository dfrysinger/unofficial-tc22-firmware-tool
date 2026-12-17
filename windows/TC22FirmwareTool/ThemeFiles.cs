using System.IO.Pipes;
using System.Runtime.InteropServices;
using Microsoft.Win32;

namespace TC22FirmwareTool;

// Files this app opens: share images (a PNG with the theme inside) and firmware (.gbn, .bin,
// .zip). .gbn opens here on a double-click unless another program already owns it; a PNG is a
// picture first, so it, .zip and .bin are only added to "Open with", never taken over. The
// association is per user (HKCU), so it needs no administrator permission, and it is written on
// every start so it follows the app if its folder moves.
internal static class ThemeFiles
{
    public const string Extension = ".png";
    private static readonly string[] FirmwareExtensions = [".gbn", ".bin", ".zip"];
    private const string ProgId = "TC22FirmwareTool.Theme";
    private const string FirmwareProgId = "TC22FirmwareTool.Firmware";
    private const string PipeName = "TC22FirmwareTool.OpenFile";
    public const string MutexName = "TC22FirmwareTool.SingleInstance";

    public static bool IsTheme(string path) =>
        path.EndsWith(Extension, StringComparison.OrdinalIgnoreCase);

    public static bool CanOpen(string path) =>
        IsTheme(path) || FirmwareExtensions.Any(ext => path.EndsWith(ext, StringComparison.OrdinalIgnoreCase));

    // (key under HKCU\Software\Classes, value name or "" for the default, value,
    //  whether to replace a value something else already set)
    internal static IReadOnlyList<(string Key, string Name, string Value, bool Replace)> RegistryEntries(string exePath)
    {
        var open = $"\"{exePath}\" \"%1\"";
        var entries = new List<(string, string, string, bool)>
        {
            (ProgId, "", "TC22 theme share image", true),
            ($@"{ProgId}\DefaultIcon", "", $"\"{exePath}\",0", true),
            ($@"{ProgId}\shell\open\command", "", open, true),
            (FirmwareProgId, "", "Firmware for the Unofficial TC22 Firmware Tool", true),
            ($@"{FirmwareProgId}\shell\open\command", "", open, true),
            (".gbn", "", FirmwareProgId, false),
            ($@"{Extension}\OpenWithProgids", ProgId, "", true),
        };
        foreach (var ext in FirmwareExtensions)
        {
            entries.Add(($@"{ext}\OpenWithProgids", FirmwareProgId, "", true));
        }
        return entries;
    }

    public static void Register(string exePath)
    {
        try
        {
            using var classes = Registry.CurrentUser.CreateSubKey(@"Software\Classes");
            foreach (var (key, name, value, replace) in RegistryEntries(exePath))
            {
                using var entry = classes.CreateSubKey(key);
                var current = entry.GetValue(name) as string;
                if (current != value && (replace || string.IsNullOrEmpty(current)))
                {
                    entry.SetValue(name, value);
                }
            }
            SHChangeNotify(0x08000000, 0, IntPtr.Zero, IntPtr.Zero);  // SHCNE_ASSOCCHANGED
        }
        catch (Exception)
        {
            // Double-click is a convenience; the editor's own buttons still open these files.
        }
    }

    // A second copy of the app (a theme double-clicked while it's open) hands the file
    // to the first one instead of starting another editor on the same port.
    public static bool SendToRunningApp(string? path)
    {
        try
        {
            using var pipe = new NamedPipeClientStream(".", PipeName, PipeDirection.Out);
            pipe.Connect(3000);
            using var writer = new StreamWriter(pipe);
            writer.WriteLine(path ?? "");
            return true;
        }
        catch (Exception)
        {
            return false;
        }
    }

    public static async Task ListenAsync(Action<string> open, CancellationToken cancel)
    {
        while (!cancel.IsCancellationRequested)
        {
            try
            {
                using var pipe = new NamedPipeServerStream(
                    PipeName, PipeDirection.In, 1, PipeTransmissionMode.Byte,
                    PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
                await pipe.WaitForConnectionAsync(cancel);
                using var reader = new StreamReader(pipe);
                var line = await reader.ReadLineAsync(cancel);
                open(line ?? "");
            }
            catch (OperationCanceledException)
            {
                return;
            }
            catch (IOException)
            {
            }
        }
    }

    [DllImport("shell32.dll")]
    private static extern void SHChangeNotify(int eventId, uint flags, IntPtr item1, IntPtr item2);
}
