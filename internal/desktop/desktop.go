package desktop

import (
	"context"
	"errors"
	"fmt"
	"os"
	"time"

	"github.com/egoist/mygo"
	"github.com/egoist/mygo/ui"
	"github.com/tianbot/tb-verify/internal/plugincheck"
	"github.com/tianbot/tb-verify/internal/pluginregistry"
	"github.com/tianbot/tb-verify/internal/protocol"
	"github.com/tianbot/tb-verify/internal/session"
)

type BindDevice func(plugincheck.SessionPackage, string, *session.Request) error

type installedPlugin struct {
	pkg     pluginregistry.Package
	catalog plugincheck.Catalog
	err     error
}

type shell struct {
	theme, page, target                  string
	window                               *mygo.Window
	ctx                                  context.Context
	registry                             *pluginregistry.Registry
	manager                              *session.Manager
	bind                                 BindDevice
	plugins                              []installedPlugin
	selected                             string
	form                                 *form
	pkg                                  plugincheck.SessionPackage
	baseline                             plugincheck.BaselineOption
	busy, closeRequested, closeAfterStop bool
	message                              string
	installPath                          string
	remove                               *pluginregistry.Package
	historyView
	sessionView
}

func Run(theme, page string, width, height int, autoClose time.Duration, target string,
	registry *pluginregistry.Registry, manager *session.Manager, bind BindDevice) error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	app := &shell{theme: theme, page: page, target: target, registry: registry, manager: manager, bind: bind, ctx: ctx}
	mygo.App.SetName("tb-verify")
	mygo.App.WhenReady(func() {
		mygo.Theme.SetSource(mygo.ThemeSource(theme))
		win := mygo.NewWindow(mygo.WindowOptions{
			Title: "tb-verify", Width: width, Height: height, MinWidth: 960, MinHeight: 640,
			Content: ui.View(app.view),
		})
		app.window = win
		app.syncSession()
		win.OnClose(func(event *mygo.CloseEvent) {
			if app.active() {
				event.PreventDefault()
				app.closeRequested = true
				win.Invalidate()
			}
		})
		win.OnClosed(mygo.App.Quit)
		win.Show()
		app.reload(nil)
		if page == "history" {
			app.refreshHistory()
		}
		go func() {
			ticker := time.NewTicker(100 * time.Millisecond)
			defer ticker.Stop()
			for {
				select {
				case <-ctx.Done():
					return
				case <-ticker.C:
					win.Invalidate()
				}
			}
		}()
		if autoClose > 0 {
			time.AfterFunc(autoClose, func() {
				win.Update(func() {
					if run := manager.Current(); run != nil {
						run.Cancel()
					}
					app.closeAfterStop = true
				})
			})
		}
	})
	err := mygo.App.Run()
	cancel()
	if run := manager.Current(); run != nil {
		run.Cancel()
		final, waitErr := run.Wait(context.Background())
		if final.RecoveryRequired {
			err = errors.Join(err, session.ErrRecoveryRequired)
		}
		err = errors.Join(err, waitErr)
	}
	return err
}

func (a *shell) reload(change func() error) {
	a.busy, a.message = true, ""
	go func() {
		var operationErr error
		if change != nil {
			operationErr = change()
		}
		packages, err := a.registry.List()
		plugins := make([]installedPlugin, 0, len(packages))
		for _, pkg := range packages {
			item := installedPlugin{pkg: pkg}
			root, err := os.OpenRoot(pkg.CodeDir)
			if err != nil {
				item.err = err
			} else {
				item.catalog, item.err = plugincheck.Inspect(root, a.target, pkg.Result)
				root.Close()
			}
			plugins = append(plugins, item)
		}
		a.window.Update(func() {
			a.busy = false
			if err == nil {
				a.plugins = plugins
			}
			if err := errors.Join(operationErr, err); err != nil {
				a.message = err.Error()
			}
			a.selected, a.form = "", nil
		})
	}()
}

func (a *shell) choose(pkg pluginregistry.Package, product plugincheck.ProductOption, baseline plugincheck.BaselineOption, key string) {
	a.busy, a.message, a.form, a.selected = true, "", nil, key
	go func() {
		loaded, form, err := a.load(pkg, product.ID, baseline)
		a.window.Update(func() {
			a.busy = false
			if err != nil {
				a.message = err.Error()
				return
			}
			a.pkg, a.form, a.baseline = loaded, form, baseline
		})
	}()
}

func (a *shell) load(pkg pluginregistry.Package, product string, baseline plugincheck.BaselineOption) (plugincheck.SessionPackage, *form, error) {
	root, err := os.OpenRoot(pkg.CodeDir)
	if err != nil {
		return plugincheck.SessionPackage{}, nil, err
	}
	defer root.Close()
	loaded, err := plugincheck.LoadForRun(root, a.target, pkg.Result, product, baseline.ID, baseline.Revision)
	if err != nil {
		return loaded, nil, err
	}
	spec, err := a.manager.DescribeForm(a.ctx, loaded)
	if err != nil {
		return loaded, nil, err
	}
	form, err := parseForm(spec)
	return loaded, form, err
}

func (a *shell) start() {
	if a.form == nil || a.bind == nil || a.busy || a.active() || a.snapshot.RecoveryRequired {
		return
	}
	inputs, err := a.form.values()
	if err == nil {
		err = protocol.ValidateInputs(a.pkg.InputSchema, inputs)
	}
	if err != nil {
		a.message = err.Error()
		return
	}
	installed, err := a.registry.Resolve(a.pkg.ID, a.pkg.Version)
	if err != nil || installed.Result != a.pkg.Result {
		a.selected, a.form = "", nil
		a.message = "插件版本已变更，请刷新后重新选择。"
		return
	}
	req := session.Request{Package: a.pkg, PublicInputs: inputs, HardwareRevision: a.baseline.Revision, Interactive: true}
	if err := a.bind(a.pkg, a.baseline.Revision, &req); err != nil {
		a.message = err.Error()
		return
	}
	if _, err := a.manager.Start(a.ctx, req); err != nil {
		a.message = err.Error()
		return
	}
	a.page, a.message = "checks", ""
	a.syncSession()
}

func (a *shell) view(c *ui.Context) {
	a.syncSession()
	if a.closeAfterStop && !a.active() && !a.snapshot.RecoveryRequired {
		a.closeAfterStop = false
		go mygo.App.Quit()
	}
	ui.Row(c).Fill().AlignItems(ui.Stretch).Children(func() {
		ui.Column(c).Width(208).Shrink(0).Padding(18).Gap(10).Background(c.Theme().Surface).Children(func() {
			ui.Text(c, "TB Verify").FontSize(22).FontWeight(700)
			for _, nav := range []struct{ page, title string }{{"connection", "产品与连接"}, {"checks", "检测运行"}, {"plugins", "插件管理"}, {"history", "历史与报告"}} {
				ui.Button(c.Key(nav.page), nav.title).Height(40).FillWidth().Selected(a.page == nav.page).OnClick(func() {
					a.page, a.message = nav.page, ""
					if nav.page == "history" {
						a.refreshHistory()
					}
				})
			}
			ui.Box(c).Grow(1)
			for _, theme := range []struct{ id, label string }{{"system", "跟随系统"}, {"light", "浅色"}, {"dark", "深色"}} {
				ui.Button(c.Key(theme.id), theme.label).Selected(a.theme == theme.id).OnClick(func() {
					a.theme = theme.id
					mygo.Theme.SetSource(mygo.ThemeSource(theme.id))
				})
			}
		})
		ui.Column(c).Grow(1).MinWidth(0).MinHeight(0).Children(func() {
			ui.Scroll(c.Key(a.page)).Grow(1).MinHeight(0).Children(func() {
				ui.Column(c).Padding(24).Gap(14).FillWidth().Children(func() {
					switch a.page {
					case "connection":
						a.connection(c)
					case "plugins":
						a.manage(c)
					case "checks":
						a.detection(c)
					case "history":
						a.history(c)
					}
				})
			})
			a.controls(c)
		})
	})
}

func title(c *ui.Context, value string) {
	ui.Text(c, value).FontSize(24).FontWeight(650)
}

func (a *shell) connection(c *ui.Context) {
	title(c, "产品与连接")
	if a.bind == nil {
		ui.Text(c, "工作站未配置设备适配器。")
	} else {
		ui.Text(c, "只读模拟工作站").TextColor(c.Theme().TextMuted)
	}
	if len(a.plugins) == 0 && !a.busy {
		ui.Text(c, "请在插件管理中安装本地插件。")
	}
	for _, plugin := range a.plugins {
		if plugin.err != nil {
			continue
		}
		for _, product := range plugin.catalog.Products {
			for _, baseline := range product.Baselines {
				key := fmt.Sprintf("%q/%q/%q/%q/%q", plugin.pkg.ID, plugin.pkg.Version, product.ID, baseline.ID, baseline.Revision)
				label := fmt.Sprintf("%s · %s · %s · %s", product.Title, plugin.pkg.Version, baseline.Revision, baseline.ID)
				ui.Button(c.Key(key), label).Height(38).AlignSelf(ui.Start).
					Selected(a.selected == key).Disabled(a.busy || a.active()).OnClick(func() {
					a.choose(plugin.pkg, product, baseline, key)
				})
			}
		}
	}
	if a.form != nil && !a.active() {
		a.form.view(c.Key(a.selected))
		ui.PrimaryButton(c.Key("start"), "开始检测").Height(40).AlignSelf(ui.Start).
			Disabled(a.busy || a.bind == nil || a.snapshot.RecoveryRequired).OnClick(a.start)
	}
}

func (a *shell) manage(c *ui.Context) {
	title(c, "插件管理")
	ui.Row(c).Gap(8).Children(func() {
		for _, option := range []struct {
			label     string
			directory bool
		}{{"安装目录", true}, {"安装 ZIP", false}} {
			ui.Button(c.Key(option.label), option.label).Height(38).Disabled(a.busy || a.active()).OnClick(func() {
				a.pickInstall(option.directory)
			})
		}
		ui.Button(c, "刷新").Disabled(a.busy).OnClick(func() { a.reload(nil) })
	})
	ui.Row(c).Gap(8).Children(func() {
		ui.TextInput(c, &a.installPath).Label("本地目录或 ZIP 路径").Placeholder("本地目录或 ZIP 路径").Grow(1).Height(38)
		ui.Button(c, "安装路径").Height(38).Disabled(a.busy || a.active() || a.installPath == "").OnClick(func() {
			a.install(a.installPath)
		})
	})
	for _, plugin := range a.plugins {
		ui.Row(c.Key(plugin.pkg.ID + "@" + plugin.pkg.Version)).Gap(8).AlignItems(ui.Center).Children(func() {
			label := fmt.Sprintf("%s · %s · %s", plugin.catalog.Name, plugin.pkg.ID, plugin.pkg.Version)
			if plugin.err != nil {
				label += " · " + plugin.err.Error()
			}
			ui.Text(c, label).Grow(1)
			ui.Button(c, "卸载").Disabled(a.busy || a.active()).OnClick(func() {
				pkg := plugin.pkg
				a.remove = &pkg
			})
		})
	}
	if pkg := a.remove; pkg != nil {
		ui.Text(c, "卸载 "+pkg.ID+" @ "+pkg.Version+"？插件数据会保留。")
		ui.Row(c).Gap(8).Children(func() {
			ui.Button(c, "返回").OnClick(func() { a.remove = nil })
			ui.Button(c, "确认卸载").Disabled(a.busy || a.active()).OnClick(func() {
				a.remove = nil
				a.reload(func() error { return a.registry.Uninstall(pkg.ID, pkg.Version) })
			})
		})
	}
}

func (a *shell) pickInstall(directory bool) {
	opts := mygo.OpenDialogOptions{Parent: a.window, Directory: directory}
	if !directory {
		opts.Filters = []mygo.FileFilter{{Name: "ZIP", Extensions: []string{"zip"}}}
	}
	paths, err := mygo.Dialog.Open(opts)
	if err != nil {
		a.message = err.Error()
	} else if len(paths) > 0 {
		a.install(paths[0])
	}
}

func (a *shell) install(path string) {
	a.reload(func() error {
		_, err := a.registry.Install(path)
		return err
	})
}
