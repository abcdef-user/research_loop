using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyTitle("research_loop 安装程序")]
[assembly: AssemblyProduct("research_loop")]

internal static class Setup
{
    [STAThread]
    private static int Main(string[] args)
    {
        bool quiet = Array.IndexOf(args, "--quiet") >= 0;
        if (quiet)
        {
            Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true });
            Console.SetError(new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)) { AutoFlush = true });
        }
        else if (MessageBox.Show("安装 research_loop 并将研究接力插件添加到 Codex？",
                                 "research_loop", MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
        {
            return 0;
        }

        try
        {
            string result = Install();
            if (quiet) Console.WriteLine(result);
            else MessageBox.Show("安装完成。请重启 Codex，在新对话选择 research_loop，或输入 $research-loop:research-loop。",
                                 "research_loop", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }
        catch (Exception error)
        {
            if (quiet) Console.Error.WriteLine(error.Message);
            else MessageBox.Show(error.Message, "research_loop", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static string Install()
    {
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (String.IsNullOrWhiteSpace(local))
            local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string root = Path.Combine(local, "Programs", "ResearchLoop");
        Directory.CreateDirectory(root);
        using (File.Open(Path.Combine(root, "install.lock"), FileMode.OpenOrCreate, FileAccess.Write, FileShare.None))
        {
            string stage = Path.Combine(root, ".setup-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(stage);
            try
            {
                using (Stream payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
                using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
                    zip.ExtractToDirectory(stage);
                var processInfo = new ProcessStartInfo(Path.Combine(stage, "plugin", "runtime", "python", "python.exe"),
                    "-E -X utf8 -B \"" + Path.Combine(stage, "install.py") + "\"")
                {
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    StandardOutputEncoding = Encoding.UTF8,
                    StandardErrorEncoding = Encoding.UTF8
                };
                using (Process process = Process.Start(processInfo))
                {
                    Task<string> output = process.StandardOutput.ReadToEndAsync();
                    Task<string> error = process.StandardError.ReadToEndAsync();
                    process.WaitForExit();
                    if (process.ExitCode != 0) throw new InvalidOperationException(error.Result.Trim());
                    return output.Result.Trim();
                }
            }
            finally
            {
                Directory.Delete(stage, true);
            }
        }
    }
}
