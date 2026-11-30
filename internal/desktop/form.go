package desktop

import (
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strconv"
	"strings"

	"github.com/egoist/mygo/ui"
)

type condition struct {
	Op, Field  string
	Value      any
	Values     []any
	Condition  *condition
	Conditions []condition
}

type formField struct {
	ID, Kind, Label string
	Required        bool
	Choices         []string
	VisibleWhen     *condition
	text            string
	checked         bool
}

type formBlock struct {
	ID, Kind string
	Optional bool
	Props    struct {
		Text    string
		Fields  []*formField
		Items   []struct{ Label string }
		Columns []string
		Rows    [][]json.RawMessage
	}
}

type form struct {
	Blocks []formBlock
	fields map[string]*formField
}

func parseForm(data json.RawMessage) (*form, error) {
	out := &form{fields: make(map[string]*formField)}
	if err := json.Unmarshal(data, out); err != nil {
		return nil, err
	}
	blocks := make(map[string]bool)
	for _, block := range out.Blocks {
		if blocks[block.ID] {
			return nil, fmt.Errorf("表单区块 ID 重复：%s", block.ID)
		}
		blocks[block.ID] = true
		switch block.Kind {
		case "text", "checklist", "table", "form":
		default:
			if !block.Optional {
				return nil, fmt.Errorf("工作站暂不支持表单区块 %s", block.Kind)
			}
		}
		for _, field := range block.Props.Fields {
			if _, exists := out.fields[field.ID]; exists {
				return nil, fmt.Errorf("表单字段 ID 重复：%s", field.ID)
			}
			out.fields[field.ID] = field
		}
	}
	return out, nil
}

func (f *form) visible(field *formField) bool {
	return f.matches(field.VisibleWhen, map[string]bool{field.ID: true})
}

func (f *form) matches(test *condition, visiting map[string]bool) bool {
	if test == nil {
		return true
	}
	switch test.Op {
	case "all":
		for _, child := range test.Conditions {
			if !f.matches(&child, visiting) {
				return false
			}
		}
		return true
	case "any":
		return slices.ContainsFunc(test.Conditions, func(child condition) bool { return f.matches(&child, visiting) })
	case "not":
		return !f.matches(test.Condition, visiting)
	case "eq", "in":
		field := f.fields[test.Field]
		if field == nil || visiting[field.ID] {
			return false
		}
		visiting[field.ID] = true
		defer delete(visiting, field.ID)
		if !f.matches(field.VisibleWhen, visiting) {
			return false
		}
		value, err := field.value()
		if err != nil || value == nil {
			return false
		}
		if test.Op == "eq" {
			return reflect.DeepEqual(value, test.Value)
		}
		return slices.ContainsFunc(test.Values, func(choice any) bool { return reflect.DeepEqual(value, choice) })
	}
	return false
}

func (f *formField) value() (any, error) {
	if f.Kind == "secret" {
		if f.Required {
			return nil, fmt.Errorf("工作站未配置凭据提供程序：%s", f.Label)
		}
		return nil, nil
	}
	if f.Kind == "boolean" {
		return f.checked, nil
	}
	if strings.TrimSpace(f.text) == "" {
		if f.Required {
			return nil, fmt.Errorf("请填写 %s", f.Label)
		}
		return nil, nil
	}
	if f.Kind == "number" {
		number, err := strconv.ParseFloat(f.text, 64)
		if err != nil || !json.Valid([]byte(f.text)) {
			return nil, fmt.Errorf("%s 需要有效数字", f.Label)
		}
		return number, nil
	}
	return f.text, nil
}

func (f *form) values() (json.RawMessage, error) {
	values := make(map[string]any)
	for _, block := range f.Blocks {
		for _, field := range block.Props.Fields {
			if !f.visible(field) {
				continue
			}
			value, err := field.value()
			if err != nil {
				return nil, err
			}
			if value != nil {
				values[field.ID] = value
			}
		}
	}
	return json.Marshal(values)
}

func (f *form) view(c *ui.Context) {
	for _, block := range f.Blocks {
		ui.Column(c.Key(block.ID)).Gap(8).FillWidth().Children(func() {
			switch block.Kind {
			case "text":
				ui.Text(c, block.Props.Text)
			case "checklist":
				for _, item := range block.Props.Items {
					ui.Text(c, item.Label)
				}
			case "table":
				ui.Text(c, strings.Join(block.Props.Columns, " | ")).FontWeight(650)
				for _, row := range block.Props.Rows {
					cells := make([]string, len(row))
					for index, cell := range row {
						cells[index] = string(cell)
					}
					ui.Text(c, strings.Join(cells, " | "))
				}
			case "form":
				for _, field := range block.Props.Fields {
					if f.visible(field) {
						field.view(c.Key(field.ID))
					}
				}
			}
		})
	}
}

func (f *formField) view(c *ui.Context) {
	label := f.Label
	if f.Required {
		label += " *"
	}
	ui.Column(c).Gap(5).FillWidth().Children(func() {
		switch f.Kind {
		case "boolean":
			ui.Checkbox(c, &f.checked, label)
		case "enum":
			ui.Text(c, label)
			ui.Row(c).Gap(6).Children(func() {
				for _, choice := range f.Choices {
					ui.Button(c.Key("choice:"+choice), choice).Selected(choice == f.text).OnClick(func() {
						f.text = choice
					})
				}
				if !f.Required {
					ui.Button(c.Key("clear"), "清除").OnClick(func() { f.text = "" })
				}
			})
		case "secret":
			ui.Text(c, label+" · 凭据提供程序未配置")
		default:
			ui.Text(c, label)
			ui.TextInput(c, &f.text).Label(label).Height(38).FillWidth()
		}
	})
}
