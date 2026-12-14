// One-click Windows setup and launcher for AGY Mobile Bridge. C# 5 only - see build-exe.ps1.
// Flags: --repo <path> (skip repo detection), --check [--out <file>] (print status JSON, no window).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace AgyBridgeSetup
{
    internal static class Native
    {
        [DllImport("kernel32.dll")]
        public static extern bool AttachConsole(int processId);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr window);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr window);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr window, int command);

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);
    }

    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            bool check = false;
            string repo = null, outFile = null;
            for (int i = 0; i < args.Length; i++)
            {
                if (string.Equals(args[i], "--check", StringComparison.OrdinalIgnoreCase)) check = true;
                else if (string.Equals(args[i], "--repo", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length) repo = args[++i];
                else if (string.Equals(args[i], "--out", StringComparison.OrdinalIgnoreCase) && i + 1 < args.Length) outFile = args[++i];
            }
            if (check) return Check(repo, outFile);

            Native.SetProcessDPIAware();
            bool createdNew;
            using (Mutex mutex = new Mutex(true, "Local\\AgyBridgeSetup_v1", out createdNew))
            {
                if (!createdNew)
                {
                    FocusOther();
                    return 0;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new SetupForm(Inspector.FindRepo(repo)));
                GC.KeepAlive(mutex);
            }
            return 0;
        }

        private static int Check(string repo, string outFile)
        {
            try
            {
                string json = new JavaScriptSerializer().Serialize(Inspector.Collect(Inspector.FindRepo(repo)));
                try
                {
                    Native.AttachConsole(-1);
                    Console.Out.WriteLine(json);
                    Console.Out.Flush();
                }
                catch (IOException) { } // no usable console
                if (outFile != null) File.WriteAllText(outFile, json, new UTF8Encoding(false));
                return 0;
            }
            catch (Exception)
            {
                return 1; // never print details: they could quote the config file
            }
        }

        private static void FocusOther()
        {
            using (Process me = Process.GetCurrentProcess())
            {
                foreach (Process other in Process.GetProcessesByName(me.ProcessName))
                {
                    if (other.Id != me.Id && other.MainWindowHandle != IntPtr.Zero)
                    {
                        if (Native.IsIconic(other.MainWindowHandle)) Native.ShowWindow(other.MainWindowHandle, 9);
                        Native.SetForegroundWindow(other.MainWindowHandle);
                    }
                    other.Dispose();
                }
            }
        }
    }

    // Read-only status probes shared by --check and the window. Results never contain tokens.
    internal static class Inspector
    {
        public static string FindRepo(string over)
        {
            if (!string.IsNullOrEmpty(over)) return Path.GetFullPath(over);
            string start = AppDomain.CurrentDomain.BaseDirectory;
            for (DirectoryInfo dir = new DirectoryInfo(start); dir != null; dir = dir.Parent)
            {
                if (File.Exists(Path.Combine(dir.FullName, "sync\\sync.py")) && File.Exists(Path.Combine(dir.FullName, "relay\\relay.py")))
                    return dir.FullName;
            }
            return start;
        }

        public static string ConfigPath(string repo)
        {
            return Path.Combine(repo, "sync\\config.json");
        }

        // null when missing or unreadable. Parser messages are dropped on purpose: they echo the file, token included.
        public static Dictionary<string, object> ReadConfig(string path)
        {
            try
            {
                if (!File.Exists(path)) return null;
                return new JavaScriptSerializer().DeserializeObject(File.ReadAllText(path)) as Dictionary<string, object>;
            }
            catch (Exception)
            {
                return null;
            }
        }

        public static string Value(Dictionary<string, object> map, string key)
        {
            object value;
            return map != null && map.TryGetValue(key, out value) && value is string ? (string)value : "";
        }

        public static bool IsToken(string token)
        {
            return token.Trim().Length > 0 && !token.StartsWith("REPLACE_WITH_", StringComparison.Ordinal);
        }

        // https anywhere, http for localhost only; no embedded credentials.
        public static bool TryUrl(string raw, out Uri url)
        {
            if (!Uri.TryCreate((raw ?? "").Trim(), UriKind.Absolute, out url) || url.Host.Length == 0 || url.UserInfo.Length > 0)
                return false;
            return url.Scheme == Uri.UriSchemeHttps
                || (url.Scheme == Uri.UriSchemeHttp && (url.Host == "localhost" || url.Host == "127.0.0.1"));
        }

        // Every token this PC knows about, longest first so overlapping values are fully removed.
        public static List<string> Secrets(string repo, string typed)
        {
            List<string> found = new List<string>();
            found.Add(typed);
            foreach (string file in new string[] { ConfigPath(repo), Path.Combine(repo, "relay\\config.json") })
            {
                Dictionary<string, object> config = ReadConfig(file);
                found.Add(Value(config, "sync_token"));
                found.Add(Value(config, "relay_token"));
            }
            found.Add(Environment.GetEnvironmentVariable("AGY_SYNC_TOKEN"));
            found.Add(Environment.GetEnvironmentVariable("AGY_RELAY_TOKEN"));
            found.RemoveAll(delegate(string s) { return s == null || s.Trim().Length < 4; });
            found.Sort(delegate(string a, string b) { return b.Length - a.Length; });
            return found;
        }

        public static string Scrub(string line, List<string> secrets)
        {
            foreach (string secret in secrets) line = line.Replace(secret, "[REDACTED]").Replace(secret.Trim(), "[REDACTED]");
            return line;
        }

        public static string OnPath(string name)
        {
            foreach (string entry in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(';'))
            {
                try
                {
                    string dir = entry.Trim().Trim('"');
                    if (dir.Length > 0 && Path.IsPathRooted(dir) && File.Exists(Path.Combine(dir, name))) return Path.Combine(dir, name);
                }
                catch (ArgumentException) { } // malformed PATH entry
            }
            return null;
        }

        public static Encoding Oem()
        {
            return Encoding.GetEncoding(CultureInfo.CurrentCulture.TextInfo.OEMCodePage);
        }

        public static Dictionary<string, object> Collect(string repo)
        {
            Dictionary<string, object> result = new Dictionary<string, object>();
            result["repo_root"] = repo;

            string py = OnPath("py.exe");
            result["python"] = Map("found", py != null, "path", py ?? "");

            string path = ConfigPath(repo);
            Dictionary<string, object> config = ReadConfig(path);
            Uri url;
            bool urlOk = TryUrl(Value(config, "worker_url"), out url);
            string shown = urlOk ? Scrub(url.GetLeftPart(UriPartial.Path).TrimEnd('/'), Secrets(repo, null)) : "";
            result["config"] = Map("exists", File.Exists(path), "valid_json", config != null, "path", path,
                "worker_url", shown, "has_token", IsToken(Value(config, "sync_token")));

            string agy = Environment.GetEnvironmentVariable("AGY_BIN");
            if (string.IsNullOrEmpty(agy)) agy = Value(config, "agy_bin");
            if (agy.Length == 0 || !File.Exists(agy)) agy = OnPath("agy.exe") ?? OnPath("agy.cmd") ?? OnPath("agy.bat");
            bool usable = agy != null; // the relay task can find it
            if (agy == null)
            {
                string local = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "agy\\bin\\agy.exe");
                if (File.Exists(local)) agy = local;
            }
            result["agy"] = Map("found", agy != null, "path", agy ?? "", "on_path", usable);

            result["sync_task"] = Task("AgyMobileBridgeSync");
            result["relay_task"] = Task("AgyMobileBridgeRelay");
            result["tray"] = Tray();
            return result;
        }

        private static Dictionary<string, object> Map(params object[] pairs)
        {
            Dictionary<string, object> map = new Dictionary<string, object>();
            for (int i = 0; i + 1 < pairs.Length; i += 2) map[(string)pairs[i]] = pairs[i + 1];
            return map;
        }

        private static Dictionary<string, object> Task(string name)
        {
            try
            {
                ProcessStartInfo info = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "schtasks.exe"),
                    "/Query /TN \"" + name + "\" /FO CSV /NH");
                info.CreateNoWindow = true;
                info.UseShellExecute = false;
                info.RedirectStandardOutput = true;
                info.RedirectStandardError = true;
                info.StandardOutputEncoding = Oem();
                using (Process p = new Process())
                {
                    StringBuilder output = new StringBuilder();
                    p.StartInfo = info;
                    p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) output.AppendLine(e.Data); };
                    p.ErrorDataReceived += delegate { };
                    p.Start();
                    p.BeginOutputReadLine();
                    p.BeginErrorReadLine();
                    if (!p.WaitForExit(10000))
                    {
                        p.Kill();
                        return Map("installed", false, "state", "unknown (query timed out)");
                    }
                    p.WaitForExit(); // drain output
                    if (p.ExitCode != 0) return Map("installed", false, "state", "not installed");
                    string first = output.ToString().Trim().Split('\n')[0].Trim();
                    string[] cells = first.Split(new string[] { "\",\"" }, StringSplitOptions.None);
                    return Map("installed", true, "state", cells[cells.Length - 1].Trim('"'));
                }
            }
            catch (Exception)
            {
                return Map("installed", false, "state", "unknown (query failed)");
            }
        }

        private static Dictionary<string, object> Tray()
        {
            bool running = false, registered = false;
            try
            {
                Process[] found = Process.GetProcessesByName("AgyRemoteTray");
                running = found.Length > 0;
                foreach (Process p in found) p.Dispose();
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey("Software\\Microsoft\\Windows\\CurrentVersion\\Run"))
                {
                    registered = key != null && key.GetValue("AgyRemoteControlTray") != null;
                }
            }
            catch (Exception) { } // report as absent
            return Map("running", running, "registered", registered);
        }
    }

    internal sealed class SetupForm : Form
    {
        private static readonly Color Back = Color.FromArgb(0x0D, 0x11, 0x17);
        private static readonly Color PanelBack = Color.FromArgb(0x16, 0x1B, 0x22);
        private static readonly Color Fore = Color.FromArgb(0xE6, 0xED, 0xF3);
        private static readonly Color Muted = Color.FromArgb(0x8B, 0x94, 0x9E);
        private static readonly Color Edge = Color.FromArgb(0x30, 0x36, 0x3D);
        private static readonly Color Primary = Color.FromArgb(0x23, 0x86, 0x36);
        private static readonly Color Green = Color.FromArgb(0x3F, 0xB9, 0x50);
        private static readonly Color Amber = Color.FromArgb(0xD2, 0x99, 0x22);
        private static readonly Color Red = Color.FromArgb(0xF8, 0x51, 0x49);
        private static readonly string[] Names = new string[] {
            "Python (py)", "Antigravity CLI (agy)", "Bridge Config (sync\\config.json)",
            "PC Sync Task (AgyMobileBridgeSync)", "PC Plan Fallback Relay (AgyMobileBridgeRelay)", "Remote Control Tray (AgyRemoteTray)" };

        private readonly string repo;
        private readonly Label[] dots = new Label[6];
        private readonly Label[] details = new Label[6];
        private readonly TextBox urlBox = new TextBox();
        private readonly TextBox tokenBox = new TextBox();
        private readonly TextBox log = new TextBox();
        private readonly CheckBox syncCheck = new CheckBox();
        private readonly CheckBox relayCheck = new CheckBox();
        private readonly CheckBox trayCheck = new CheckBox();
        private readonly List<Button> buttons = new List<Button>();
        private bool busy;

        public SetupForm(string repoRoot)
        {
            repo = repoRoot;
            SuspendLayout();
            Text = "AGY Mobile Bridge Setup";
            BackColor = Back;
            ForeColor = Fore;
            Font = new Font("Segoe UI", 9F);
            ClientSize = new Size(740, 660);
            MinimumSize = new Size(640, 560);
            StartPosition = FormStartPosition.CenterScreen;
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); }
            catch (ArgumentException) { } // network path: keep the default icon

            TableLayoutPanel root = Grid(1, Back);
            root.Dock = DockStyle.Fill;
            root.AutoSize = false;
            root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));

            Label title = Caption("AGY Mobile Bridge — Windows Setup & Launcher", Fore);
            title.Font = new Font("Segoe UI Semibold", 14F);
            AddRow(root, title);
            AddRow(root, Caption("Zero-terminal PC setup for Sync, Antigravity Plan PC Fallback, and Tray", Muted));
            AddRow(root, StatusPanel());
            AddRow(root, ConfigPanel());
            AddRow(root, ButtonBar());

            log.Multiline = true;
            log.ReadOnly = true;
            log.MaxLength = 0;
            log.ScrollBars = ScrollBars.Vertical;
            log.Font = new Font("Consolas", 9F);
            log.BackColor = Color.FromArgb(0x01, 0x04, 0x09);
            log.ForeColor = Fore;
            log.BorderStyle = BorderStyle.FixedSingle;
            log.Dock = DockStyle.Fill;
            root.RowStyles.Add(new RowStyle(SizeType.Percent, 100F));
            root.Controls.Add(log, 0, root.RowCount++);

            Controls.Add(root);
            AutoScaleDimensions = new SizeF(96F, 96F);
            AutoScaleMode = AutoScaleMode.Dpi;
            ResumeLayout(false);
            PerformLayout();

            LoadFields();
        }

        private static TableLayoutPanel Grid(int columns, Color back)
        {
            TableLayoutPanel grid = new TableLayoutPanel();
            grid.ColumnCount = columns;
            grid.RowCount = 0;
            grid.AutoSize = true;
            grid.Dock = DockStyle.Top;
            grid.BackColor = back;
            grid.Padding = new Padding(8);
            return grid;
        }

        private static void AddRow(TableLayoutPanel grid, Control control)
        {
            grid.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            grid.Controls.Add(control, 0, grid.RowCount++);
        }

        private static Label Caption(string text, Color color)
        {
            Label label = new Label();
            label.UseMnemonic = false;
            label.Text = text;
            label.AutoSize = true;
            label.ForeColor = color;
            label.Anchor = AnchorStyles.Left;
            return label;
        }

        private Control StatusPanel()
        {
            TableLayoutPanel grid = Grid(3, PanelBack);
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            for (int i = 0; i < Names.Length; i++)
            {
                dots[i] = Caption("●", Muted);
                details[i] = Caption("checking...", Muted);
                details[i].AutoSize = false;
                details[i].AutoEllipsis = true;
                details[i].Height = 18;
                details[i].Anchor = AnchorStyles.Left | AnchorStyles.Right;
                grid.RowStyles.Add(new RowStyle(SizeType.AutoSize));
                grid.Controls.Add(dots[i], 0, i);
                grid.Controls.Add(Caption(Names[i], Fore), 1, i);
                grid.Controls.Add(details[i], 2, i);
            }
            grid.RowCount = Names.Length;
            return grid;
        }

        private Control ConfigPanel()
        {
            TableLayoutPanel grid = Grid(3, PanelBack);
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100F));
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            foreach (TextBox box in new TextBox[] { urlBox, tokenBox })
            {
                box.BackColor = Back;
                box.ForeColor = Fore;
                box.BorderStyle = BorderStyle.FixedSingle;
                box.Anchor = AnchorStyles.Left | AnchorStyles.Right;
            }
            tokenBox.UseSystemPasswordChar = true;
            CheckBox show = new CheckBox();
            show.Text = "Show";
            show.AutoSize = true;
            show.CheckedChanged += delegate { tokenBox.UseSystemPasswordChar = !show.Checked; };

            grid.Controls.Add(Caption("Worker URL", Fore), 0, 0);
            grid.Controls.Add(urlBox, 1, 0);
            grid.Controls.Add(Caption("Sync / Relay Token", Fore), 0, 1);
            grid.Controls.Add(tokenBox, 1, 1);
            grid.Controls.Add(show, 2, 1);

            syncCheck.Text = "Install PC Conversation Sync (at logon)";
            relayCheck.Text = "Install PC Plan Relay Fallback (runs when Linux Cloud VM is offline)";
            trayCheck.Text = "Install Remote Control System Tray";
            syncCheck.Checked = true;
            relayCheck.Checked = true;
            int row = 2;
            foreach (CheckBox box in new CheckBox[] { syncCheck, relayCheck, trayCheck })
            {
                box.AutoSize = true;
                grid.Controls.Add(box, 0, row++);
                grid.SetColumnSpan(box, 3);
            }
            grid.RowCount = row;
            return grid;
        }

        private Control ButtonBar()
        {
            FlowLayoutPanel bar = new FlowLayoutPanel();
            bar.AutoSize = true;
            bar.Dock = DockStyle.Top;
            AddButton(bar, "Setup && Start Selected", delegate { SetupSelected(); }).BackColor = Primary;
            AddButton(bar, "Save Config", delegate { if (SaveConfig()) RunBusy(null); });
            AddButton(bar, "Test Connection", delegate { TestConnection(); });
            AddButton(bar, "Open Bridge", delegate { OpenBridge(); });
            AddButton(bar, "Uninstall Tasks", delegate { Uninstall(); });
            AddButton(bar, "Refresh", delegate
            {
                if (urlBox.Text.Length == 0 && tokenBox.Text.Length == 0) LoadFields();
                RunBusy(null);
            });
            return bar;
        }

        private Button AddButton(Control parent, string text, EventHandler onClick)
        {
            Button button = new Button();
            button.Text = text;
            button.AutoSize = true;
            button.MinimumSize = new Size(96, 32);
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderColor = Edge;
            button.BackColor = PanelBack;
            button.ForeColor = Fore;
            button.Click += onClick;
            parent.Controls.Add(button);
            buttons.Add(button);
            return button;
        }

        private void LoadFields()
        {
            string path = Inspector.ConfigPath(repo);
            Dictionary<string, object> config = Inspector.ReadConfig(path);
            if (config == null)
            {
                if (File.Exists(path)) Append("sync\\config.json is not valid JSON.");
                return;
            }
            string url = Inspector.Value(config, "worker_url"), token = Inspector.Value(config, "sync_token");
            urlBox.Text = url.IndexOf('<') < 0 ? url : "";
            tokenBox.Text = Inspector.IsToken(token) ? token : "";
        }

        // Thread-safe.
        private void Append(string line)
        {
            if (InvokeRequired)
            {
                try { BeginInvoke((MethodInvoker)delegate { Append(line); }); }
                catch (InvalidOperationException) { } // closing
                return;
            }
            if (IsDisposed) return;
            if (log.TextLength > 200000) log.Text = log.Text.Substring(log.TextLength - 100000);
            log.AppendText(DateTime.Now.ToString("HH:mm:ss") + "  " + line + "\r\n");
        }

        private void SetBusy(bool value)
        {
            busy = value;
            UseWaitCursor = value;
            foreach (Button button in buttons) button.Enabled = !value;
        }

        // Runs work (may be null) off the UI thread, then re-reads status. Buttons stay disabled throughout.
        private void RunBusy(ThreadStart work)
        {
            if (busy) return;
            SetBusy(true);
            Thread thread = new Thread((ThreadStart)delegate
            {
                Dictionary<string, object> status = null;
                try
                {
                    if (work != null) work();
                }
                catch (Exception ex)
                {
                    Append("Error: " + Inspector.Scrub(ex.Message, Inspector.Secrets(repo, null)));
                }
                try { status = Inspector.Collect(repo); }
                catch (Exception) { Append("Status check failed."); }
                try
                {
                    BeginInvoke((MethodInvoker)delegate
                    {
                        if (status != null) ApplyStatus(status);
                        SetBusy(false);
                    });
                }
                catch (InvalidOperationException) { } // closing
            });
            thread.IsBackground = true;
            thread.Start();
        }

        private void SetStatus(int row, Color color, string text)
        {
            dots[row].ForeColor = color;
            details[row].Text = text;
        }

        private void ApplyStatus(Dictionary<string, object> status)
        {
            Dictionary<string, object> python = (Dictionary<string, object>)status["python"];
            SetStatus(0, (bool)python["found"] ? Green : Red,
                (bool)python["found"] ? (string)python["path"] : "not found - install Python 3.9+ with the py launcher");

            Dictionary<string, object> agy = (Dictionary<string, object>)status["agy"];
            if (!(bool)agy["found"]) SetStatus(1, Red, "not found (needed for the relay and tray)");
            else if (!(bool)agy["on_path"]) SetStatus(1, Amber, "not on PATH: " + (string)agy["path"]);
            else SetStatus(1, Green, (string)agy["path"]);

            Dictionary<string, object> config = (Dictionary<string, object>)status["config"];
            string url = (string)config["worker_url"];
            if (!(bool)config["exists"]) SetStatus(2, Red, "missing - enter the URL and token below");
            else if (!(bool)config["valid_json"]) SetStatus(2, Red, "not valid JSON");
            else if (url.Length == 0) SetStatus(2, Amber, "worker_url is missing or invalid");
            else if (!(bool)config["has_token"]) SetStatus(2, Amber, "sync_token is not set");
            else SetStatus(2, Green, url);

            ApplyTask(3, (Dictionary<string, object>)status["sync_task"], Red);
            ApplyTask(4, (Dictionary<string, object>)status["relay_task"], Amber);

            Dictionary<string, object> tray = (Dictionary<string, object>)status["tray"];
            bool running = (bool)tray["running"], registered = (bool)tray["registered"];
            SetStatus(5, running && registered ? Green : Amber,
                (running ? "running" : "not running") + (registered ? ", starts at logon" : ", not set to start at logon"));
        }

        private void ApplyTask(int row, Dictionary<string, object> task, Color missing)
        {
            string state = (string)task["state"];
            SetStatus(row, !(bool)task["installed"] ? missing : state == "Running" ? Green : Amber, state);
        }

        // Validates the fields and merges them into sync\config.json, keeping every other key.
        private bool SaveConfig()
        {
            Uri url;
            string token = tokenBox.Text.Trim();
            if (!Inspector.TryUrl(urlBox.Text, out url))
            {
                Append("Worker URL must be https:// (or http://localhost / http://127.0.0.1).");
                return false;
            }
            if (!Inspector.IsToken(token))
            {
                Append("Enter the Sync / Relay Token (the Worker's SYNC_TOKEN).");
                return false;
            }
            string path = Inspector.ConfigPath(repo), temp = path + ".tmp";
            if (!Directory.Exists(Path.GetDirectoryName(path)))
            {
                Append("No sync folder under " + repo + ". Keep this program in the repository folder.");
                return false;
            }
            Dictionary<string, object> config = Inspector.ReadConfig(path);
            if (config == null)
            {
                if (File.Exists(path) && MessageBox.Show(this, "sync\\config.json is not valid JSON. Replace it? Other settings in it will be lost.",
                    Text, MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                    return false;
                config = new Dictionary<string, object>();
            }
            config["worker_url"] = urlBox.Text.Trim().TrimEnd('/');
            config["sync_token"] = token;
            try
            {
                try
                {
                    File.WriteAllText(temp, new JavaScriptSerializer().Serialize(config), new UTF8Encoding(false));
                    if (File.Exists(path)) File.Replace(temp, path, null);
                    else File.Move(temp, path);
                }
                finally
                {
                    if (File.Exists(temp)) File.Delete(temp);
                }
            }
            catch (Exception ex)
            {
                Append("Could not save config: " + ex.Message);
                return false;
            }
            Append("Saved sync\\config.json.");
            if (File.Exists(Path.Combine(repo, "relay\\config.json")))
                Append("Note: relay\\config.json exists and the PC relay uses it instead of these values.");
            return true;
        }

        // Worker thread. Streams scrubbed output to the log; returns the exit code, or -1.
        private int Execute(string file, string arguments, Encoding encoding, List<string> secrets)
        {
            ManualResetEvent outDone = new ManualResetEvent(false), errDone = new ManualResetEvent(false);
            using (Process p = new Process())
            {
                p.StartInfo.FileName = file;
                p.StartInfo.Arguments = arguments;
                p.StartInfo.WorkingDirectory = repo;
                p.StartInfo.CreateNoWindow = true;
                p.StartInfo.UseShellExecute = false;
                p.StartInfo.RedirectStandardInput = true;
                p.StartInfo.RedirectStandardOutput = true;
                p.StartInfo.RedirectStandardError = true;
                p.StartInfo.StandardOutputEncoding = encoding;
                p.StartInfo.StandardErrorEncoding = encoding;
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (e.Data == null) outDone.Set();
                    else Append(Inspector.Scrub(e.Data, secrets));
                };
                p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e)
                {
                    if (e.Data == null) errDone.Set();
                    else Append(Inspector.Scrub(e.Data, secrets));
                };
                p.Start();
                p.StandardInput.Close(); // nothing may wait on a prompt
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                if (!p.WaitForExit(600000))
                {
                    p.Kill();
                    Append("Timed out after 10 minutes.");
                    return -1;
                }
                // Bounded: a launched background app (the tray) may keep the pipes open.
                outDone.WaitOne(3000);
                errDone.WaitOne(3000);
                return p.ExitCode;
            }
        }

        private void RunScripts(string[] scripts)
        {
            List<string> secrets = Inspector.Secrets(repo, tokenBox.Text.Trim());
            RunBusy(delegate
            {
                int failed = 0;
                string shell = Path.Combine(Environment.SystemDirectory, "WindowsPowerShell\\v1.0\\powershell.exe");
                foreach (string script in scripts)
                {
                    string path = Path.Combine(repo, script);
                    Append("> " + script);
                    int code = -1;
                    if (!File.Exists(path)) Append("Script not found: " + path);
                    else code = Execute(shell, "-NoProfile -ExecutionPolicy Bypass -File \"" + path + "\"", Inspector.Oem(), secrets);
                    if (code != 0) failed++;
                    Append(code == 0 ? "OK: " + script : "FAILED (exit " + code + "): " + script);
                }
                Append(failed == 0 ? "Done." : "Finished with " + failed + " failure(s); see above.");
            });
        }

        private void SetupSelected()
        {
            bool needsConfig = syncCheck.Checked || relayCheck.Checked;
            if ((needsConfig || urlBox.Text.Length > 0 || tokenBox.Text.Length > 0) && !SaveConfig()) return;
            List<string> scripts = new List<string>();
            if (syncCheck.Checked) scripts.Add("setup\\install-startup.ps1");
            if (relayCheck.Checked) scripts.Add("relay\\install-windows.ps1");
            if (trayCheck.Checked) scripts.Add("tray\\install-startup.ps1");
            if (scripts.Count == 0) Append("No components selected.");
            else RunScripts(scripts.ToArray());
        }

        private void Uninstall()
        {
            List<string> scripts = new List<string>();
            List<string> names = new List<string>();
            if (syncCheck.Checked) { scripts.Add("setup\\uninstall-startup.ps1"); names.Add("PC Conversation Sync"); }
            if (relayCheck.Checked) { scripts.Add("relay\\uninstall-windows.ps1"); names.Add("PC Plan Relay Fallback"); }
            if (trayCheck.Checked) { scripts.Add("tray\\uninstall-startup.ps1"); names.Add("Remote Control System Tray"); }
            if (scripts.Count == 0) Append("Check the components to uninstall first.");
            else if (MessageBox.Show(this, "Uninstall the checked components?\n\n" + string.Join("\n", names.ToArray()), Text,
                MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
                RunScripts(scripts.ToArray());
        }

        private void TestConnection()
        {
            string script = Path.Combine(repo, "relay\\relay.py"), py = Inspector.OnPath("py.exe");
            if (py == null || !File.Exists(script))
            {
                Append(py == null ? "Python launcher (py) not found." : "Not found: " + script);
                return;
            }
            Dictionary<string, object> config = Inspector.ReadConfig(Inspector.ConfigPath(repo));
            if (urlBox.Text.Trim().TrimEnd('/') != Inspector.Value(config, "worker_url").TrimEnd('/')
                || tokenBox.Text.Trim() != Inspector.Value(config, "sync_token"))
                Append("Note: testing the saved config; use Save Config to test the values above.");
            List<string> secrets = Inspector.Secrets(repo, tokenBox.Text.Trim());
            RunBusy(delegate
            {
                Append("> relay\\relay.py --check");
                int code = Execute(py, "-I -X utf8 \"" + script + "\" --check", Encoding.UTF8, secrets);
                Append(code == 0 ? "Connection test passed." : "Connection test failed (exit " + code + ").");
            });
        }

        private void OpenBridge()
        {
            Uri url;
            if (!Inspector.TryUrl(urlBox.Text, out url))
            {
                Append("Enter a valid https:// Worker URL first.");
                return;
            }
            try
            {
                ProcessStartInfo info = new ProcessStartInfo(url.AbsoluteUri);
                info.UseShellExecute = true;
                Process.Start(info);
            }
            catch (Exception ex)
            {
                Append("Could not open the browser: " + ex.Message);
            }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            int enabled = 1;
            Native.DwmSetWindowAttribute(Handle, 20, ref enabled, sizeof(int)); // dark title bar
        }

        protected override void OnLoad(EventArgs e)
        {
            base.OnLoad(e);
            // Stay on screen at high DPI.
            Rectangle area = Screen.FromControl(this).WorkingArea;
            MinimumSize = new Size(Math.Min(MinimumSize.Width, area.Width), Math.Min(MinimumSize.Height, area.Height));
            Size = new Size(Math.Min(Width, area.Width), Math.Min(Height, area.Height));
            CenterToScreen();
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            Append("Repository: " + repo);
            RunBusy(null);
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (busy && e.CloseReason == CloseReason.UserClosing && MessageBox.Show(this, "An operation is still running. Close anyway?",
                Text, MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                e.Cancel = true;
            base.OnFormClosing(e);
        }
    }
}
