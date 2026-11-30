using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace OrcaWorkbench
{
    internal sealed class BackendStatus
    {
        public string state { get; set; }
        public bool paired { get; set; }
        public string device_id { get; set; }
        public string device_name { get; set; }
        public bool totp_configured { get; set; }
        public string auth_mode { get; set; }
        public bool? authentication_enabled { get; set; }
        public bool local_access_enabled { get; set; }
        public bool control_paused { get; set; }
        public string authorization_source { get; set; }
        public string control_state { get; set; }
        public string control_agent { get; set; }
        public string workspace { get; set; }
        public bool desktop_enabled { get; set; }
        public string desktop_busy_channel { get; set; }
        public object activities { get; set; }
        public object tasks { get; set; }
        public object recent { get; set; }
        public string error { get; set; }
    }

    // Owns the packaged local-tools service (local-backend.exe).
    // Credentials stay inside that service; protocol lines and stderr are never
    // persisted. Ported from the original launcher with three changes: the
    // service binary ships next to the app instead of inside it, a busy service
    // mutex is detected before starting, and user-facing (Chinese) service
    // messages are shown when they cannot carry a credential.
    internal sealed class LocalBackend : IDisposable
    {
        private readonly string origin;
        private readonly SemaphoreSlim writes = new SemaphoreSlim(1, 1);
        private readonly bool multipleChannels;
        private readonly object gate = new object();
        private Process process;
        private StreamWriter input;
        private OwnedProcessJob job;
        private readonly Dictionary<string, TaskCompletionSource<string>> pending = new Dictionary<string, TaskCompletionSource<string>>();
        private bool closing, disposed;
        public string Root { get; private set; }
        public bool Started { get { lock (gate) return process != null && !disposed; } }

        public LocalBackend(string baseUrl, string root = null, bool multipleChannels = false)
        {
            origin = baseUrl;
            this.multipleChannels = multipleChannels;
            Root = root ?? DefaultRoot();
        }

        public static string DefaultRoot()
        {
            string overrideRoot = Environment.GetEnvironmentVariable("CLOUD_STUDIO_BACKEND_ROOT")
                ?? Environment.GetEnvironmentVariable("ORCA_WORKBENCH_BACKEND_ROOT");
            if (!String.IsNullOrWhiteSpace(overrideRoot) && Path.IsPathRooted(overrideRoot)) return Path.GetFullPath(overrideRoot).TrimEnd('\\');
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CloudStudio", "LocalTools");
        }

        public static string SourceExecutable
        {
            get
            {
                string onedir = Path.Combine(AppPaths.AppDirectory, "backend", "cloud-studio-local-backend", "cloud-studio-local-backend.exe");
                if (File.Exists(onedir)) return onedir;
                return Path.Combine(AppPaths.AppDirectory, "backend", "local-backend.exe");
            }
        }

        // Same name the service creates (backend.py): sha256(resolved root, casefolded)[:24].
        public static string ServiceMutexName(string root)
        {
            string normalized = Path.GetFullPath(root).TrimEnd('\\').ToLowerInvariant();
            using (SHA256 sha = SHA256.Create())
            {
                string hex = BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(normalized))).Replace("-", "").ToLowerInvariant();
                return "Local\\CloudStudioBackend-" + hex.Substring(0, 24);
            }
        }

        public bool ServiceHeldElsewhere
        {
            get
            {
                if (Started) return false;
                Mutex existing;
                if (!Mutex.TryOpenExisting(ServiceMutexName(Root), out existing)) return false;
                existing.Dispose();
                return true;
            }
        }

        internal static string CommandLine(string id, string method, object parameters)
        { return Json.Write(new { id = id, method = method, @params = parameters ?? new { } }); }

        internal static string AuthMode(BackendStatus status)
        { return status.auth_mode == "hybrid" || status.auth_mode == "off" ? status.auth_mode : "totp"; }

        internal static bool CanConnect(BackendStatus status)
        { return status.paired && (AuthMode(status) != "totp" || status.totp_configured); }

        internal static string Result(string line, string expectedId)
        {
            Dictionary<string, object> reply;
            try { reply = Json.Read<Dictionary<string, object>>(line); }
            catch { throw new SafeFailure("本机工具返回的信息无法使用，请重新打开程序。"); }
            object id, ok, result;
            if (reply == null || !reply.TryGetValue("id", out id) || !String.Equals(Convert.ToString(id), expectedId, StringComparison.Ordinal) ||
                !reply.TryGetValue("ok", out ok) || !(ok is bool))
                throw new SafeFailure("本机工具返回的信息无法使用，请重新打开程序。");
            if (!(bool)ok)
            {
                object error;
                reply.TryGetValue("error", out error);
                throw new SafeFailure(SafeServiceMessage(error as string));
            }
            return reply.TryGetValue("result", out result) ? Json.Write(result) : "null";
        }

        // The service only passes its own Chinese ValueError texts through; still,
        // refuse anything that looks like it could carry a token or address.
        internal static string SafeServiceMessage(string message)
        {
            const string fallback = "本机操作未完成。请检查验证码、连接状态和工作目录后重试。";
            if (String.IsNullOrWhiteSpace(message) || message.Length > 200 || LauncherConfig.ContainsControl(message)) return fallback;
            if (!Regex.IsMatch(message, @"[\u4e00-\u9fff]")) return fallback;
            if (Regex.IsMatch(message, @"[A-Za-z0-9_\-+/=]{20,}") || message.IndexOf("://", StringComparison.Ordinal) >= 0) return fallback;
            return message.Trim();
        }

        private string Extract()
        {
            string source = SourceExecutable;
            if (!File.Exists(source)) throw new SafeFailure("此版本缺少本机工具组件，请重新安装或先构建 pc-bridge/local-backend。");
            // When shipped as an --onedir bundle (with sibling _internal/ DLLs), run in place
            // so endpoint protection never blocks runtime self-extraction.
            if (Directory.Exists(Path.Combine(Path.GetDirectoryName(source), "_internal"))) return source;
            byte[] bytes = File.ReadAllBytes(source);
            string hash;
            using (SHA256 sha = SHA256.Create()) hash = BitConverter.ToString(sha.ComputeHash(bytes)).Replace("-", "").ToLowerInvariant();
            string directory = Path.Combine(Root, "backend", hash);
            Directory.CreateDirectory(directory);
            string target = Path.Combine(directory, "local-backend.exe");
            bool valid = false;
            if (File.Exists(target)) using (SHA256 sha = SHA256.Create())
                valid = BitConverter.ToString(sha.ComputeHash(File.ReadAllBytes(target))).Replace("-", "").ToLowerInvariant() == hash;
            if (!valid)
            {
                string temporary = Path.Combine(directory, Guid.NewGuid().ToString("N") + ".pending");
                try
                {
                    File.WriteAllBytes(temporary, bytes);
                    if (File.Exists(target)) File.Replace(temporary, target, null); else File.Move(temporary, target);
                }
                finally { if (File.Exists(temporary)) File.Delete(temporary); }
            }
            return target;
        }

        private void Start()
        {
            lock (gate)
            {
                if (closing || disposed) throw new SafeFailure("本机工具正在关闭。");
                if (process != null) return;
                if (ServiceHeldElsewhere)
                    throw new SafeFailure("本机工具正在被另一个窗口使用（通常是旧版启动器）。请先在旧版托盘菜单中选择“退出并断开”。");
                string executable = Extract();
                OwnedProcessJob owned = new OwnedProcessJob();
                Process candidate = new Process();
                candidate.StartInfo = new ProcessStartInfo(Assembly.GetExecutingAssembly().Location,
                    "--local-backend-host " + Quote(executable) + " " + Quote(Root) + " " + Quote(origin) + (multipleChannels ? " orca,t3" : ""))
                {
                    UseShellExecute = false, CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden,
                    RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                    StandardOutputEncoding = new UTF8Encoding(false), StandardErrorEncoding = new UTF8Encoding(false),
                    WorkingDirectory = Root
                };
                Directory.CreateDirectory(Root);
                candidate.EnableRaisingEvents = true;
                candidate.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
                {
                    lock (gate)
                    {
                        if (candidate != process || e.Data == null || e.Data.Length > 1024 * 1024) return;
                        try
                        {
                            Dictionary<string, object> reply = Json.Read<Dictionary<string, object>>(e.Data);
                            object id;
                            TaskCompletionSource<string> response;
                            if (reply != null && reply.TryGetValue("id", out id) && pending.TryGetValue(Convert.ToString(id), out response))
                                response.TrySetResult(e.Data);
                        }
                        catch { FailPending("本机工具通信失败，请重新打开程序。"); }
                    }
                };
                candidate.ErrorDataReceived += delegate { /* Drain without retaining secrets. */ };
                candidate.Exited += delegate { lock (gate) if (candidate == process) FailPending("本机工具已停止，请重试。"); };
                try
                {
                    // The helper waits for a marker before launching anything, so every
                    // descendant (even a onefile bootloader's child) joins this job.
                    candidate.Start();
                    owned.Assign(candidate);
                    process = candidate; job = owned;
                    input = new StreamWriter(candidate.StandardInput.BaseStream, new UTF8Encoding(false)) { AutoFlush = true, NewLine = "\n" };
                    candidate.BeginOutputReadLine(); candidate.BeginErrorReadLine();
                    input.WriteLine("ORCA_START_OWNED_BACKEND");
                }
                catch
                {
                    try { if (!candidate.HasExited) candidate.Kill(); } catch { }
                    owned.Dispose(); candidate.Dispose();
                    throw new SafeFailure("无法启动本机工具，请检查文件权限或重新安装。");
                }
            }
        }

        internal static string Quote(string value)
        {
            if (String.IsNullOrEmpty(value)) return "\"\"";
            if (value.IndexOf('"') >= 0 || value.IndexOf('\r') >= 0 || value.IndexOf('\n') >= 0) throw new InvalidOperationException();
            return "\"" + value.TrimEnd('\\') + "\"";
        }

        public Task<string> Call(string method, object parameters = null)
        { return Request(method, parameters, (method == "register_device" || method == "channel_register_device") || !Started ? 30000 : method == "status" ? 3000 : 8000, false); }

        private void FailPending(string message)
        {
            foreach (TaskCompletionSource<string> response in pending.Values)
                response.TrySetException(new SafeFailure(message));
        }

        private async Task<string> Request(string method, object parameters, int timeout, bool shuttingDown)
        {
            string id = Guid.NewGuid().ToString("N");
            TaskCompletionSource<string> response = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            try
            {
                if (!shuttingDown) await Task.Run((Action)Start).ConfigureAwait(false);
                lock (gate)
                {
                    if (process == null || disposed || (closing && !shuttingDown)) throw new SafeFailure("本机工具未启动。");
                    pending.Add(id, response);
                }
                // Only the physical line write is serialized. The backend gives each
                // channel its own queue, so one channel cannot block another's status.
                if (!await writes.WaitAsync(timeout).ConfigureAwait(false)) throw new SafeFailure("本机工具正忙，请稍后查看状态。");
                try { await input.WriteLineAsync(CommandLine(id, method, parameters)).ConfigureAwait(false); }
                finally { writes.Release(); }
                if (await Task.WhenAny(response.Task, Task.Delay(timeout)).ConfigureAwait(false) != response.Task)
                {
                    // A late result is ignored by ID. Never kill the shared process
                    // or replay this mutation: another channel may have active tasks.
                    if (!multipleChannels) Terminate();
                    throw new SafeFailure(multipleChannels ? "此操作尚未确认，请查看对应工作台的状态；另一工作台保持连接。" : "本机工具响应超时，连接已停止。请重试。");
                }
                return Result(await response.Task.ConfigureAwait(false), id);
            }
            catch (SafeFailure) { throw; }
            catch
            {
                if (!multipleChannels) Terminate();
                throw new SafeFailure("本机工具通信未获确认，请查看对应工作台的状态。");
            }
            finally { lock (gate) pending.Remove(id); }
        }
        private static async Task CompleteWriteAndRead(Task write, Task<string> read)
        { await write.ConfigureAwait(false); await read.ConfigureAwait(false); }

        public async Task Shutdown()
        {
            lock (gate) { if (closing || disposed) return; closing = true; }
            try { if (Started) await Request("shutdown", null, 2500, true).ConfigureAwait(false); }
            catch { }
            finally { Terminate(); }
        }
        private void Terminate()
        {
            lock (gate)
            {
                FailPending("本机工具已停止。");
                if (job != null) { job.Dispose(); job = null; }
                if (process != null) { try { if (!process.HasExited) process.Kill(); } catch { } process.Dispose(); process = null; }
                if (input != null) { try { input.Dispose(); } catch { } input = null; }
            }
        }
        public void Dispose() { lock (gate) { closing = true; disposed = true; } Terminate(); }

        // Headless copy mode of this same EXE. Stdin is the startup barrier, not
        // a persisted token. Closing the parent pipe before assignment exits idle.
        public static int RunOwnedHost(string executable, string root, string baseUrl, string channels = null)
        {
            try
            {
                Stream source = Console.OpenStandardInput();
                StringBuilder marker = new StringBuilder();
                int value;
                while ((value = source.ReadByte()) >= 0 && value != 10)
                { if (marker.Length >= 32) return 2; if (value != 13) marker.Append((char)value); }
                if (marker.ToString() != "ORCA_START_OWNED_BACKEND") return 2;
                using (Process child = new Process())
                {
                    child.StartInfo = new ProcessStartInfo(executable, "--service --root " + Quote(root) + " --origin " + Quote(baseUrl) + (channels == "orca,t3" ? " --channels orca,t3" : ""))
                    {
                        UseShellExecute = false, CreateNoWindow = true, WindowStyle = ProcessWindowStyle.Hidden,
                        RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                        WorkingDirectory = root
                    };
                    child.Start();
                    Task incoming = Pump(source, child.StandardInput.BaseStream);
                    Task outgoing = Pump(child.StandardOutput.BaseStream, Console.OpenStandardOutput());
                    Task errors = child.StandardError.BaseStream.CopyToAsync(Stream.Null);
                    child.WaitForExit();
                    Task.WhenAll(outgoing, errors).Wait(1500);
                    return child.ExitCode;
                }
            }
            catch { return 2; }
        }
        private static async Task Pump(Stream source, Stream target)
        {
            byte[] block = new byte[8192]; int read;
            while ((read = await source.ReadAsync(block, 0, block.Length).ConfigureAwait(false)) > 0)
            {
                await target.WriteAsync(block, 0, read).ConfigureAwait(false);
                await target.FlushAsync().ConfigureAwait(false);
            }
        }
    }

    internal sealed class OwnedProcessJob : IDisposable
    {
        private IntPtr handle;
        public OwnedProcessJob()
        {
            handle = CreateJobObject(IntPtr.Zero, null);
            if (handle == IntPtr.Zero) throw new InvalidOperationException();
            ExtendedLimit info = new ExtendedLimit(); info.BasicLimitInformation.LimitFlags = 0x00002000; // KILL_ON_JOB_CLOSE
            int length = Marshal.SizeOf(typeof(ExtendedLimit));
            IntPtr memory = Marshal.AllocHGlobal(length);
            try
            {
                Marshal.StructureToPtr(info, memory, false);
                if (!SetInformationJobObject(handle, 9, memory, (uint)length)) { Dispose(); throw new InvalidOperationException(); }
            }
            finally { Marshal.FreeHGlobal(memory); }
        }
        public void Assign(Process process) { if (!AssignProcessToJobObject(handle, process.Handle)) throw new InvalidOperationException(); }
        public void Dispose() { IntPtr previous = Interlocked.Exchange(ref handle, IntPtr.Zero); if (previous != IntPtr.Zero) CloseHandle(previous); GC.SuppressFinalize(this); }
        ~OwnedProcessJob() { Dispose(); }
        [StructLayout(LayoutKind.Sequential)] private struct BasicLimit
        { public long PerProcessUserTimeLimit, PerJobUserTimeLimit; public uint LimitFlags; public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize; public uint ActiveProcessLimit; public UIntPtr Affinity; public uint PriorityClass, SchedulingClass; }
        [StructLayout(LayoutKind.Sequential)] private struct IoCounters
        { public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount, ReadTransferCount, WriteTransferCount, OtherTransferCount; }
        [StructLayout(LayoutKind.Sequential)] private struct ExtendedLimit
        { public BasicLimit BasicLimitInformation; public IoCounters IoInfo; public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed; }
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr CreateJobObject(IntPtr attributes, string name);
        [DllImport("kernel32.dll", SetLastError = true)] private static extern bool SetInformationJobObject(IntPtr job, int type, IntPtr info, uint length);
        [DllImport("kernel32.dll", SetLastError = true)] private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr handle);
    }
}
