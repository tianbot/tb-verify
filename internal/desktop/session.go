package desktop

import (
	"encoding/json"
	"fmt"
	"maps"
	"strings"

	"github.com/egoist/mygo/ui"
	"github.com/tianbot/tb-verify/internal/session"
)

type sessionView struct {
	run         *session.Run
	snapshot    session.Snapshot
	cursor      uint64
	states      map[string]string
	progress    map[string]string
	logs        []string
	promptID    string
	promptForm  *form
	promptError string
}

func (a *shell) syncSession() {
	run := a.manager.Current()
	if run == nil {
		a.snapshot = a.manager.Snapshot()
		return
	}
	if run != a.run {
		a.sessionView = sessionView{run: run, states: make(map[string]string), progress: make(map[string]string)}
	}
	if !a.active() && a.snapshot.RunID != "" {
		return
	}
	a.snapshot = run.Snapshot()
	events := run.Events(a.cursor)
	a.cursor += uint64(len(events))
	for _, event := range events {
		var payload struct {
			State, Level, Message string
			Completed, Total      uint64
		}
		switch event.Type {
		case "step.state_changed":
			if json.Unmarshal(event.Payload, &payload) == nil {
				a.states[event.StepID] = payload.State
			}
		case "host.progress", "host.log":
			if json.Unmarshal(event.Payload, &payload) != nil {
				continue
			}
			message := payload.Message
			if payload.Total > 0 {
				message += fmt.Sprintf(" (%d/%d)", payload.Completed, payload.Total)
			}
			if event.Type == "host.progress" {
				a.progress[event.StepID] = message
			}
			a.logs = append(a.logs, fmt.Sprintf("%s %s %s %s", event.OccurredAt.Local().Format("15:04:05"), event.StepID, payload.Level, message))
		}
	}
	if len(a.logs) > 100 {
		a.logs = append([]string(nil), a.logs[len(a.logs)-100:]...)
	}
	if prompt := a.snapshot.Prompt; prompt == nil {
		a.promptID, a.promptError, a.promptForm = "", "", nil
	} else if prompt.ID != a.promptID {
		a.promptID, a.promptError = prompt.ID, ""
		form, err := parseForm(prompt.Body)
		a.promptForm = form
		if err != nil {
			a.promptError = err.Error()
		}
	}
}

func (a *shell) active() bool {
	switch a.snapshot.State {
	case session.Connecting, session.Running, session.Stopping:
		return true
	}
	return false
}

func (a *shell) stop() {
	if a.run != nil && a.run.Cancel() {
		a.message = ""
		a.syncSession()
	}
}

type checkResult struct {
	CheckID, Verdict, ReasonCode, Message string
	Measurements                          []struct {
		Key, Unit, Quality string
		Value              json.RawMessage
	}
	Criteria json.RawMessage
}

func (a *shell) detection(c *ui.Context) {
	title(c, "检测运行")
	if a.snapshot.RunID == "" {
		ui.Text(c, "尚无检测会话。")
		return
	}
	ui.Text(c, a.snapshot.RunID).TextColor(c.Theme().TextMuted)
	a.askOperator(c)
	var plan struct {
		Steps []struct {
			ID, Title string
			CheckIDs  []string
		}
	}
	_ = json.Unmarshal(a.snapshot.Plan, &plan)
	results := make(map[string]checkResult)
	for _, raw := range a.snapshot.Results {
		var result checkResult
		if json.Unmarshal(raw, &result) == nil {
			results[result.CheckID] = result
		}
	}
	for _, step := range plan.Steps {
		ui.Column(c.Key(step.ID)).Padding(12).Gap(6).FillWidth().Background(c.Theme().Surface).Radius(8).Children(func() {
			state := a.states[step.ID]
			if state == "" {
				state = "QUEUED"
			}
			ui.Text(c, step.Title+" · "+state).FontSize(17).FontWeight(650)
			if progress := a.progress[step.ID]; progress != "" {
				ui.Text(c, progress)
			}
			for _, checkID := range step.CheckIDs {
				if result, ok := results[checkID]; ok {
					ui.Text(c, fmt.Sprintf("%s · %s · %s", checkID, result.Verdict, result.ReasonCode)).FontWeight(650)
					if result.Message != "" {
						ui.Text(c, result.Message).Selectable()
					}
					for _, measurement := range result.Measurements {
						ui.Text(c, fmt.Sprintf("%s · %s %s · %s", measurement.Key, measurement.Value, measurement.Unit, measurement.Quality))
					}
					if len(result.Criteria) > 0 && string(result.Criteria) != "null" {
						ui.Text(c, "判定依据 "+string(result.Criteria)).Selectable()
					}
				} else {
					ui.Text(c, checkID+" · PENDING")
				}
			}
		})
	}
	ui.Text(c, "实时日志").FontSize(17).FontWeight(650)
	if len(a.logs) == 0 {
		ui.Text(c, "暂无日志。").TextColor(c.Theme().TextMuted)
	} else {
		ui.Text(c, strings.Join(a.logs, "\n")).Selectable()
	}
}

func (a *shell) askOperator(c *ui.Context) {
	if a.promptID == "" || a.snapshot.State != session.Running {
		return
	}
	ui.Column(c.Key(a.promptID)).Gap(8).Padding(14).Background(c.Theme().Surface).Children(func() {
		ui.Text(c, "等待人工确认").FontWeight(650)
		ui.Text(c, a.snapshot.Prompt.Title)
		if a.promptForm != nil {
			a.promptForm.view(c)
		}
		if a.promptError != "" {
			ui.Text(c, a.promptError).TextColor(ui.Hex("#c64c3f"))
		}
		ui.Row(c).Gap(8).Children(func() {
			ui.PrimaryButton(c, "确认并继续").Disabled(a.promptForm == nil).OnClick(func() {
				values, err := a.promptForm.values()
				if err == nil {
					err = a.run.Answer(a.promptID, values)
				}
				if err != nil {
					a.promptError = err.Error()
				}
			})
			ui.Button(c, "拒绝并停止").OnClick(a.stop)
		})
	})
}

func (a *shell) controls(c *ui.Context) {
	ui.Column(c).Shrink(0).Padding(16).Gap(8).Background(c.Theme().Surface).Children(func() {
		if a.message != "" {
			ui.Text(c, a.message).TextColor(ui.Hex("#c64c3f"))
		}
		if a.snapshot.Error != "" {
			ui.Text(c, a.snapshot.Error).TextColor(c.Theme().TextMuted)
		}
		if a.snapshot.ArchiveError != "" {
			ui.Text(c, "证据归档失败："+a.snapshot.ArchiveError).TextColor(ui.Hex("#c64c3f"))
		}
		if a.snapshot.RecoveryRequired {
			ui.Text(c, "需要现场恢复。请核验设备已安全停止，并由工作站管理员完成恢复。").FontWeight(650)
		}
		ui.Row(c).Gap(10).AlignItems(ui.Center).Children(func() {
			ui.Column(c).Grow(1).Gap(4).Children(func() {
				label := string(a.snapshot.State)
				if a.snapshot.Cancelled {
					label += " · 已请求停止"
				}
				if a.snapshot.Conclusion != "" {
					label += " · 整机结论 " + a.snapshot.Conclusion
				}
				ui.Text(c, label).FontWeight(650)
				if a.snapshot.ConclusionReason == "PRODUCTION_DELIVERY_NOT_SUPPORTED" {
					ui.Text(c, "当前只读运行时不提供生产放行。").TextColor(c.Theme().TextMuted)
				}
				complete := 0
				for state := range maps.Values(a.states) {
					if state == "SUCCEEDED" {
						complete++
					}
				}
				var plan struct{ Steps []json.RawMessage }
				if json.Unmarshal(a.snapshot.Plan, &plan) == nil && len(plan.Steps) > 0 {
					ui.Progress(c, float64(complete)/float64(len(plan.Steps))).Width(150)
					ui.Text(c, fmt.Sprintf("%d / %d 步完成", complete, len(plan.Steps)))
				}
			})
			if a.promptID != "" && a.page != "checks" {
				ui.PrimaryButton(c, "查看人工确认").OnClick(func() { a.page = "checks" })
			}
			if a.closeRequested && a.active() {
				ui.Button(c, "返回检测").OnClick(func() { a.closeRequested = false; a.page = "checks" })
				ui.Button(c, "停止后关闭").OnClick(func() { a.closeAfterStop = true; a.stop() })
			}
			ui.Button(c.Key("stop"), "立即请求停止").Height(44).
				Background(ui.Hex("#a32d2a")).TextColor(ui.Hex("#ffffff")).
				Disabled(a.snapshot.State != session.Running && a.snapshot.State != session.Connecting).OnClick(a.stop)
		})
	})
}
