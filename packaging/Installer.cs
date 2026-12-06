using System;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Threading.Tasks;
using System.Diagnostics;
using System.Drawing;
using System.Windows.Forms;

internal static class Installer {
    [STAThread] static int Main(string[] args) {
        try {
            if (args.Length == 2 && args[0] == "--extract-test") { Extract(args[1]); return 0; }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new Wizard()); return 0;
        } catch (Exception e) {
            if(args.Length > 0) { Console.Error.WriteLine(e.Message); return 1; }
            MessageBox.Show(e.Message, "安装未完成", MessageBoxButtons.OK, MessageBoxIcon.Error); return 1;
        }
    }
    internal static void Extract(string target) {
        target = Path.GetFullPath(target);
        if (target == Path.GetPathRoot(target)) throw new IOException("请选择一个单独的文件夹。");
        if (Directory.Exists(target) && Directory.EnumerateFileSystemEntries(target).GetEnumerator().MoveNext())
            throw new IOException("这个目录已有文件。请换一个空文件夹，避免覆盖已有程序或数据。");
        Directory.CreateDirectory(target);
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
        using (var zip = new ZipArchive(stream, ZipArchiveMode.Read)) {
            foreach (var entry in zip.Entries) {
                var name = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                var dest = Path.GetFullPath(Path.Combine(target, name));
                if (!dest.StartsWith(target.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                    throw new IOException("安装包包含无效路径。");
                if (entry.Name.Length == 0) { Directory.CreateDirectory(dest); continue; }
                Directory.CreateDirectory(Path.GetDirectoryName(dest));
                using (var input = entry.Open()) using(var output = File.Create(dest)) input.CopyTo(output);
            }
        }
    }
    internal static void Shortcut(string location, string target) {
        var shellType = Type.GetTypeFromProgID("WScript.Shell");
        var shell = Activator.CreateInstance(shellType);
        var link = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[]{ location });
        var type = link.GetType();
        type.InvokeMember("TargetPath", BindingFlags.SetProperty, null, link, new object[]{ Path.Combine(target,"Python312","pythonw.exe") });
        type.InvokeMember("Arguments", BindingFlags.SetProperty, null, link, new object[]{ "\"" + Path.Combine(target,"FeiyuProject","鱼鱼.pyw") + "\"" });
        type.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, link, new object[]{ target });
        type.InvokeMember("IconLocation", BindingFlags.SetProperty, null, link, new object[]{ Path.Combine(target,"assets","yuyu.ico") + ",0" });
        type.InvokeMember("Save", BindingFlags.InvokeMethod, null, link, new object[0]);
    }
}

internal sealed class Wizard : Form {
    TextBox location = new TextBox(); Button install = new Button(); Button browse = new Button(); Label status = new Label();
    string installed;
    internal Wizard() {
        Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location);
        Text = "鱼鱼 · 安装向导"; ClientSize = new Size(610, 400); FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; StartPosition = FormStartPosition.CenterScreen; Font = new Font("Microsoft YaHei UI",10F);
        Controls.Add(new Label{ Text="把鱼鱼安在这里", Left=26, Top=24, AutoSize=true, Font=new Font(Font.FontFamily,16F,FontStyle.Bold) });
        Controls.Add(new Label{ Text="公开预览版 0.1.0-preview.2\n包含程序、空白人设和 Python；不会导入任何人的记忆。\nDSH 与微信组件需完成适配后，才能连接真实聊天。", Left=28,Top=75,Width=555,Height=88 });
        location.SetBounds(28,174,448,30); location.Text=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Yuyu"); Controls.Add(location);
        browse.Text="选择文件夹"; browse.SetBounds(485,172,100,32);
        browse.Click += delegate { using(var d=new FolderBrowserDialog()){d.Description="选择一个空文件夹作为鱼鱼"; if(d.ShowDialog(this)==DialogResult.OK) location.Text=d.SelectedPath;} }; Controls.Add(browse);
        var license = new LinkLabel{Text="查看软件许可和第三方声明",Left=28,Top=218,AutoSize=true};
        license.LinkClicked += delegate { MessageBox.Show(this,"项目许可与商用授权联系方式见安装目录中的 LICENSE 和 NOTICE.md。\n第三方许可见 THIRD_PARTY_LICENSES。\nPython、Tcl/Tk 及随包依赖保留各自许可证。\n该预览安装包未签名，DSH、微信适配库及抖音采集器未随包分发。","许可与声明"); }; Controls.Add(license);
        status.SetBounds(28,255,550,55); status.Text="安装位置就是鱼鱼。请使用空文件夹。"; Controls.Add(status);
        install.Text="安装"; install.SetBounds(448,335,135,39); install.Click += async delegate { await RunInstall(); }; Controls.Add(install);
        Controls.Add(new Label{Text="无须管理员权限 · 不修改系统 PATH",Left=28,Top=347,AutoSize=true});
    }
    async Task RunInstall() {
        if(installed != null) {
            Process.Start(new ProcessStartInfo(Path.Combine(installed,"Python312","pythonw.exe"),"\""+Path.Combine(installed,"FeiyuProject","鱼鱼.pyw")+"\""){WorkingDirectory=installed,UseShellExecute=false}); Close(); return;
        }
        var target=location.Text.Trim();
        install.Enabled=false; browse.Enabled=false; location.Enabled=false; status.Text="正在安装，请稍候……";
        try {
            await Task.Run(delegate { Installer.Extract(target); });
            installed=Path.GetFullPath(target);
            try { Installer.Shortcut(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),"鱼鱼.lnk"),installed); }
            catch { status.Text="已安装。桌面快捷方式创建失败，可从安装目录双击“启动鱼鱼.cmd”。"; }
            if(status.Text.StartsWith("正在")) status.Text="安装完成。可以设置人设和模型；真实聊天连接仍需外部适配。";
            install.Text="打开鱼鱼面板"; install.Enabled=true;
        } catch(Exception e) { status.Text="没有完成安装："+e.Message; install.Enabled=true; browse.Enabled=true; location.Enabled=true; }
    }
}
