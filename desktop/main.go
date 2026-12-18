// DayCut·烛龙 desktop shell (Windows): single-instance WebView2 window
// hosting the same Python engine/server as the web edition (one engine,
// no Go reimplementation to drift). Layout next to DayCut.exe:
//
//	app/        engine.py server.py ai.py static/index.html
//	agent-cli/  canvaspr.py (+ daycut/canvaspr alias shims)
//	python/     embeddable CPython (fallback: python on PATH)
//	bin/        ffmpeg.exe ffprobe.exe (paired, same build)
//
// Usage:
//
//	DayCut.exe                  GUI (single instance; 2nd launch focuses/exits)
//	DayCut.exe cli [--json] …   agent CLI, same command surface as web edition
//	DayCut.exe --help           this help
//	DayCut.exe --version
package main

import (
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"time"
)

// version/buildDate are the single source of truth for the shell;
// desktop/build_windows.sh and build/build_web.sh carry the same
// values and fail the build if they drift from these constants.
const (
	version   = "3.2.1"
	buildDate = "20261215"
)

func exeDir() string {
	exe, err := os.Executable()
	if err != nil {
		return "."
	}
	return filepath.Dir(exe)
}

func dataDir() string {
	if d := os.Getenv("DAYCUT_DATA"); d != "" {
		return d
	}
	if runtime.GOOS == "windows" {
		if la := os.Getenv("LOCALAPPDATA"); la != "" {
			return filepath.Join(la, "DayCut")
		}
	}
	return filepath.Join(exeDir(), "data")
}

func pythonExe() (string, error) {
	cands := []string{
		filepath.Join(exeDir(), "python", "python.exe"),
		filepath.Join(exeDir(), "python", "python3"),
		filepath.Join(exeDir(), "python", "python"),
	}
	for _, c := range cands {
		if st, err := os.Stat(c); err == nil && !st.IsDir() {
			return c, nil
		}
	}
	for _, name := range []string{"python", "python3"} {
		if p, err := exec.LookPath(name); err == nil {
			return p, nil
		}
	}
	return "", fmt.Errorf("未找到 Python 运行时（随包 python/ 缺失且 PATH 无 python）")
}

func childEnv() []string {
	env := os.Environ()
	bin := filepath.Join(exeDir(), "bin")
	env = append(env, "DAYCUT_DATA="+dataDir())
	// engine finds ffmpeg/ffprobe via CANVASPR_FFMPEG/CANVASPR_FFPROBE first
	if _, err := os.Stat(filepath.Join(bin, "ffmpeg.exe")); err == nil {
		env = append(env,
			"CANVASPR_FFMPEG="+filepath.Join(bin, "ffmpeg.exe"),
			"CANVASPR_FFPROBE="+filepath.Join(bin, "ffprobe.exe"))
	}
	return env
}

// requireFile fails early with a named, actionable error when a
// bundled component is missing (partial unzip, antivirus quarantine),
// instead of surfacing a cryptic Python traceback or a dead window.
func requireFile(rel, what string) error {
	p := filepath.Join(exeDir(), rel)
	if st, err := os.Stat(p); err != nil || st.IsDir() {
		return fmt.Errorf("随包文件缺失：%s（%s）；请重新解压完整安装包，不要只拷 DayCut.exe", rel, what)
	}
	return nil
}

func runCLI(args []string) int {
	attachParentConsole()
	if err := requireFile(filepath.Join("agent-cli", "canvaspr.py"), "agent CLI"); err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		return 1
	}
	py, err := pythonExe()
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		return 1
	}
	script := filepath.Join(exeDir(), "agent-cli", "canvaspr.py")
	cmd := exec.Command(py, append([]string{script}, args...)...)
	cmd.Env = childEnv()
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := cmd.Run(); err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			return ee.ExitCode()
		}
		fmt.Fprintln(os.Stderr, "error:", err)
		return 1
	}
	return 0
}

func freePort() (int, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	return port, nil
}

func waitServer(url string, timeout time.Duration) bool {
	deadline := time.Now().Add(timeout)
	client := &http.Client{Timeout: 2 * time.Second}
	for time.Now().Before(deadline) {
		resp, err := client.Get(url + "/api/info")
		if err == nil {
			_ = resp.Body.Close()
			if resp.StatusCode == 200 {
				return true
			}
		}
		time.Sleep(200 * time.Millisecond)
	}
	return false
}

func openBrowser(url string) {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "windows":
		cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
	case "darwin":
		cmd = exec.Command("open", url)
	default:
		cmd = exec.Command("xdg-open", url)
	}
	_ = cmd.Start()
}

func runGUI() int {
	if !acquireSingleInstance() {
		// Another instance owns the window; it gets focused by the OS
		// via the mutex holder check in window code. Exit quietly.
		return 0
	}
	defer releaseSingleInstance()
	for _, req := range []struct{ rel, what string }{
		{filepath.Join("app", "server.py"), "引擎服务"},
		{filepath.Join("app", "engine.py"), "剪辑引擎"},
		{filepath.Join("app", "static", "index.html"), "剪辑界面"},
	} {
		if err := requireFile(req.rel, req.what); err != nil {
			showError("DayCut·烛龙 启动失败：" + err.Error())
			return 1
		}
	}
	py, err := pythonExe()
	if err != nil {
		showError("DayCut·烛龙 启动失败：" + err.Error())
		return 1
	}
	dd := dataDir()
	if err := os.MkdirAll(dd, 0o755); err != nil {
		showError("DayCut·烛龙 启动失败：数据目录建不了 " + dd + "：" + err.Error())
		return 1
	}
	port, err := freePort()
	if err != nil {
		showError("DayCut·烛龙 启动失败：无法分配本地端口 " + err.Error())
		return 1
	}
	server := filepath.Join(exeDir(), "app", "server.py")
	cmd := exec.Command(py, server, "--port", fmt.Sprint(port),
		"--project", filepath.Join(dd, "project.json"))
	cmd.Env = childEnv()
	cmd.Dir = dd
	logFile, _ := os.Create(filepath.Join(dd, "daycut-server.log"))
	if logFile != nil {
		cmd.Stdout, cmd.Stderr = logFile, logFile
		defer logFile.Close()
	}
	hideChildConsole(cmd)
	if err := cmd.Start(); err != nil {
		showError("DayCut·烛龙 启动失败：引擎服务起不来 " + err.Error())
		return 1
	}
	bindChildLifetime(cmd)
	defer func() {
		_ = cmd.Process.Kill()
		_, _ = cmd.Process.Wait()
	}()
	url := fmt.Sprintf("http://127.0.0.1:%d", port)
	if !waitServer(url, 30*time.Second) {
		showError("DayCut·烛龙 启动失败：引擎服务 30 秒未就绪，日志在 " +
			filepath.Join(dd, "daycut-server.log"))
		return 1
	}
	if !runNativeWindow(url) {
		// No WebView2 runtime: fall back to the default browser and
		// keep serving until the server exits / user closes console.
		openBrowser(url)
		_ = cmd.Wait()
	}
	return 0
}

func main() {
	args := os.Args[1:]
	if len(args) > 0 {
		switch args[0] {
		case "cli":
			os.Exit(runCLI(args[1:]))
		case "--help", "-h", "help":
			attachParentConsole()
			fmt.Printf("DayCut·烛龙 v%s (%s) 自研剪辑软件\n\n", version, buildDate)
			fmt.Println("  DayCut.exe                打开剪辑界面（单实例）")
			fmt.Println("  DayCut.exe cli [--json] <命令>   agent CLI（--help 看全部命令）")
			fmt.Println("  DayCut.exe --version      版本")
			fmt.Println("\n数据目录：", dataDir())
			return
		case "--version", "-v", "version":
			attachParentConsole()
			fmt.Println("DayCut·烛龙 v" + version + " (" + buildDate + ")")
			return
		default:
			// Unknown top-level argument (flag or bare word): error out,
			// never open the GUI (B-09: agent typo must not steal focus).
			attachParentConsole()
			fmt.Fprintln(os.Stderr, "未知参数："+args[0]+"（--help 看用法；无参数打开界面，cli 子命令走 agent CLI）")
			os.Exit(2)
		}
	}
	os.Exit(runGUI())
}
