package worker

import (
	"encoding/json"
	"errors"

	"github.com/MoeForge/moejs"
	"github.com/MoeForge/moejs/engine"
	"github.com/tianbot/tb-verify/internal/protocol"
)

func runtimeHost(rt *moejs.Runtime, invoke HostCall) (moejs.Value, error) {
	realm := rt.Realm()
	host, device, artifacts := realm.NewObject(), realm.NewObject(), realm.NewObject()
	for _, binding := range []struct {
		object              *moejs.Object
		name, method, input string
		async               bool
	}{
		{host, "progress", "host.progress", "HostProgressInput", false},
		{host, "log", "host.log", "HostLogInput", false},
		{host, "cancelled", "host.cancelled", "HostCancelledInput", false},
		{host, "prompt", "host.prompt", "HostPromptInput", true},
		{device, "invoke", "host.device.invoke", "HostInvokeInput", true},
		{artifacts, "saveJson", "host.artifacts.saveJson", "HostSaveJsonInput", true},
	} {
		fn := rt.Function(binding.name, 1, func(_ *moejs.Realm, _ moejs.Value, args []moejs.Value) (moejs.Value, error) {
			input := json.RawMessage(`{}`)
			if binding.name != "cancelled" {
				var err error
				input, err = rt.AppendJSONWith(nil, moejs.Arg(args, 0), moejs.JSONOptions{Strict: true})
				if err != nil {
					return moejs.Undefined(), err
				}
			}
			if len(input) > 16<<10 {
				return moejs.Undefined(), errors.New("host input exceeds limit")
			}
			if err := protocol.Validate(binding.input, input); err != nil {
				return moejs.Undefined(), err
			}
			raw, err := invoke(binding.method, input)
			if err != nil {
				return moejs.Undefined(), err
			}
			value, err := rt.ParseJSON(raw)
			if err != nil || !binding.async {
				return value, err
			}
			promise, resolve, _ := rt.NewPromise()
			return promise, resolve(value)
		})
		if err := binding.object.SetProp(realm, realm.KeyFromGoString(binding.name), fn); err != nil {
			return moejs.Undefined(), err
		}
	}
	if err := host.SetProp(realm, realm.KeyFromGoString("device"), engine.ObjectValue(device)); err != nil {
		return moejs.Undefined(), err
	}
	if err := host.SetProp(realm, realm.KeyFromGoString("artifacts"), engine.ObjectValue(artifacts)); err != nil {
		return moejs.Undefined(), err
	}
	return engine.ObjectValue(host), nil
}
