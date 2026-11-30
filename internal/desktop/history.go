package desktop

import (
	"context"
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"time"

	"github.com/egoist/mygo"
	"github.com/egoist/mygo/ui"
	"github.com/tianbot/tb-verify/internal/evidence"
)

type historyView struct {
	historyEntries                            []evidence.Entry
	historyArchive                            *evidence.Archive
	historyBusy                               bool
	historyStatus                             string
	reviewCheck, reviewOperator, reviewReason string
	reviewed                                  bool
	exportDir                                 string
}

func (a *shell) refreshHistory() {
	if a.historyBusy {
		return
	}
	a.historyBusy = true
	go func() {
		entries, err := a.manager.History().List()
		a.window.Update(func() {
			a.historyBusy = false
			a.historyEntries = entries
			if err != nil {
				a.historyStatus = err.Error()
			}
		})
	}()
}

func (a *shell) openArchive(id string) {
	a.historyBusy, a.historyStatus, a.historyArchive = true, "", nil
	a.reviewCheck, a.reviewReason = "", ""
	go func() {
		archive, err := a.manager.History().Load(id)
		a.window.Update(func() {
			a.historyBusy = false
			switch {
			case errors.Is(err, evidence.ErrIncomplete):
				a.historyStatus = "归档尚未完成，可能仍在运行或曾中断。"
			case err != nil:
				a.historyStatus = "无法验证会话归档：" + err.Error()
			default:
				a.historyArchive = &archive
			}
		})
	}()
}

func (a *shell) history(c *ui.Context) {
	title(c, "历史与报告")
	if a.historyArchive != nil {
		a.archiveDetails(c, *a.historyArchive)
	} else {
		ui.Button(c, "刷新历史").AlignSelf(ui.Start).Disabled(a.historyBusy).OnClick(a.refreshHistory)
		if len(a.historyEntries) == 0 && !a.historyBusy {
			ui.Text(c, "暂无历史会话。")
		}
		for _, entry := range a.historyEntries {
			meta := entry.Metadata
			label := meta.RunID
			if !meta.Started.IsZero() {
				label = fmt.Sprintf("%s · %s · %s", meta.Started.Local().Format("2006-01-02 15:04:05"), meta.ProductID, label)
			}
			if !entry.Ready {
				label += " · 归档未完成"
			}
			ui.Button(c.Key(meta.RunID), label).AlignSelf(ui.Start).Disabled(a.historyBusy).
				OnClick(func() { a.openArchive(meta.RunID) })
		}
	}
	if a.historyStatus != "" {
		ui.Text(c, a.historyStatus).Selectable()
	}
}

func (a *shell) archiveDetails(c *ui.Context, archive evidence.Archive) {
	ui.Row(c).Gap(8).Children(func() {
		ui.Button(c, "返回列表").Disabled(a.historyBusy).OnClick(func() {
			a.historyArchive, a.historyStatus = nil, ""
			a.refreshHistory()
		})
		ui.Button(c, "打开 HTML 报告").Disabled(a.historyBusy).OnClick(func() { a.renderArchive(archive, "preview") })
	})
	ui.Text(c, archive.Metadata.RunID).Selectable().FontWeight(650)
	ui.Text(c, fmt.Sprintf("%s · %s · 整机自动结论 %s · %d 个证据文件", archive.Metadata.ProductID,
		archive.Results.State, archive.Results.Conclusion, len(archive.Manifest.Artifacts)))
	ui.Text(c, "报告 SHA-256 "+archive.Digest).Selectable().TextColor(c.Theme().TextMuted)
	ui.Row(c).Gap(8).Children(func() {
		ui.TextInput(c, &a.exportDir).Label("导出目录").Placeholder("导出目录").Grow(1).Height(38)
		ui.Button(c, "选择目录").Disabled(a.historyBusy).OnClick(func() {
			paths, err := mygo.Dialog.Open(mygo.OpenDialogOptions{Parent: a.window, Directory: true})
			if err != nil {
				a.historyStatus = err.Error()
			} else if len(paths) > 0 {
				a.exportDir = paths[0]
			}
		})
	})
	ui.Row(c).Gap(8).Children(func() {
		for _, option := range []struct{ label, format string }{{"导出 HTML", "html"}, {"导出 Markdown", "md"}, {"导出 PDF", "pdf"}} {
			ui.Button(c.Key(option.format), option.label).Disabled(a.historyBusy || !filepath.IsAbs(a.exportDir)).
				OnClick(func() { a.renderArchive(archive, option.format) })
		}
	})
	ui.Text(c, "人工复核").FontWeight(650).FontSize(18)
	latest := make(map[string]bool)
	for _, review := range archive.Reviews {
		latest[review.CheckID] = review.Reviewed
	}
	for _, check := range archive.Checks() {
		checked := latest[check.CheckID]
		label := check.CheckID + " · " + check.Verdict
		if checked {
			label += " · 已复核"
		}
		ui.Button(c.Key(check.CheckID), label).Selected(a.reviewCheck == check.CheckID).Disabled(a.historyBusy).
			AlignSelf(ui.Start).OnClick(func() { a.reviewCheck, a.reviewed, a.reviewReason = check.CheckID, checked, "" })
	}
	if a.reviewCheck != "" {
		ui.Checkbox(c, &a.reviewed, "标记此项已复核")
		ui.TextInput(c, &a.reviewOperator).Label("复核人").Placeholder("复核人").Height(38)
		ui.TextInput(c, &a.reviewReason).Label("理由").Placeholder("复核理由").Height(38)
		ui.PrimaryButton(c, "保存复核").AlignSelf(ui.Start).
			Disabled(a.historyBusy || strings.TrimSpace(a.reviewOperator) == "" || strings.TrimSpace(a.reviewReason) == "").
			OnClick(func() { a.saveReview(archive) })
	}
	for _, review := range archive.Reviews {
		action := "取消复核"
		if review.Reviewed {
			action = "勾选复核"
		}
		ui.Text(c, fmt.Sprintf("%s · %s · %s · %s · %s", review.Time.Local().Format("2006-01-02 15:04:05"),
			review.CheckID, review.Operator, action, review.Reason)).Selectable()
	}
}

func (a *shell) saveReview(archive evidence.Archive) {
	a.historyBusy, a.historyStatus = true, ""
	check, operator, reason, reviewed := a.reviewCheck, a.reviewOperator, a.reviewReason, a.reviewed
	go func() {
		store := a.manager.History()
		err := store.Review(archive.Metadata.RunID, archive.Digest, check, operator, reason, reviewed)
		if err == nil {
			archive, err = store.Load(archive.Metadata.RunID)
		}
		a.window.Update(func() {
			a.historyBusy = false
			if err != nil {
				a.historyStatus = err.Error()
				return
			}
			a.historyArchive, a.reviewReason, a.historyStatus = &archive, "", "复核已写入。"
		})
	}()
}

func (a *shell) renderArchive(archive evidence.Archive, format string) {
	a.historyBusy, a.historyStatus = true, ""
	destination := filepath.Join(a.exportDir, archive.Metadata.RunID+"."+format)
	go func() {
		current, err := a.manager.History().Load(archive.Metadata.RunID)
		if err == nil && current.Digest != archive.Digest {
			err = evidence.ErrIntegrity
		}
		if err == nil {
			err = renderReport(a.ctx, current, format, destination)
		}
		a.window.Update(func() {
			a.historyBusy = false
			if err != nil {
				a.historyStatus = err.Error()
			} else if format != "preview" {
				a.historyStatus = "报告已导出：" + destination
			}
		})
	}()
}

func renderReport(ctx context.Context, archive evidence.Archive, format, destination string) error {
	if format == "md" {
		return evidence.Export(destination, archive.Markdown())
	}
	html, err := archive.HTML()
	if err != nil {
		return err
	}
	if format == "html" {
		return evidence.Export(destination, html)
	}
	if !mygo.WebViewAvailable() {
		return errors.New("系统 WebView 不可用，可导出 HTML 或 Markdown")
	}
	win := mygo.NewWindow(mygo.WindowOptions{Title: "TB Verify 报告", Width: 920, Height: 700, Hidden: true})
	page := win.Page()
	ready := make(chan error, 1)
	complete := func(err error) {
		select {
		case ready <- err:
		default:
		}
	}
	page.OnDidFinishLoad(func() { complete(nil) })
	page.OnDidFailLoad(func(*mygo.LoadError) { complete(errors.New("报告页面加载失败")) })
	page.LoadHTML(string(html), "")
	timeout, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	select {
	case <-timeout.Done():
		win.Destroy()
		return timeout.Err()
	case err := <-ready:
		if err != nil {
			win.Destroy()
			return err
		}
	}
	if format == "preview" {
		win.Show()
		return nil
	}
	defer win.Destroy()
	pdf, err := page.PrintToPDF(mygo.PDFOptions{PageSize: mygo.PageA4})
	if err != nil {
		return err
	}
	return evidence.Export(destination, pdf)
}
