// Compile as both a small persistent launcher and an offline, per-user installer.
using System;
using System.IO;
using System.Diagnostics;
using System.Windows.Forms;
using System.Reflection;
using System.IO.Compression;
using System.Text.RegularExpressions;
[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

class Desktop {
    static void Extract(Assembly source, string release) {
        Directory.CreateDirectory(release);
        using (var payload = source.GetManifestResourceStream("runtime"))
        using (var archive = new ZipArchive(payload, ZipArchiveMode.Read)) {
            archive.ExtractToDirectory(release);
        }
    }

#if VERIFY
    // A separate build-time helper; the distributed setup takes no output path.
    static int Main(string[] args) {
        try {
            Extract(Assembly.LoadFile(args[0]), args[1]);
            return 0;
        } catch (Exception e) {
            Console.Error.WriteLine(e);
            return 1;
        }
    }
#else
    [STAThread]
    static int Main(string[] args) {
        string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "TermLooper");
        try {
#if SETUP
            if (MessageBox.Show("安装或升级 TermLooper 到 " + root + "？请先退出托盘和服务。", "TermLooper", MessageBoxButtons.OKCancel) != DialogResult.OK) return 0;
            string release = Path.Combine(root, "releases", Guid.NewGuid().ToString("N"));
            Extract(Assembly.GetExecutingAssembly(), release);
            string action = "install";
#else
            string id = File.ReadAllText(Path.Combine(root, "current.txt"));
            if (!Regex.IsMatch(id, @"\A[a-f0-9]{32}\z")) throw new InvalidDataException();
            string release = Path.Combine(root, "releases", id);
            string action = args.Length == 1 && args[0] == "rollback" ? "rollback" : "run";
#endif
            var start = new ProcessStartInfo(Path.Combine(release, "pythonw.exe"), "-X utf8 -m terminal_agent.desktop " + action);
            start.UseShellExecute = false;
            start.WorkingDirectory = release;
            using (var child = Process.Start(start)) {
                if (action == "run") return 0;
                child.WaitForExit();
                return child.ExitCode;
            }
        } catch (Exception e) {
            MessageBox.Show("无法安装或启动 TermLooper。请检查安装文件和磁盘空间。\n" + e.Message, "TermLooper");
            return 1;
        }
    }
#endif
}
