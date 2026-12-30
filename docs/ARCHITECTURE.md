# Architecture: where things live and what may depend on what

For people changing the code. What the product does is in the
[guide](GUIDE.md); what the panel and the host agree on is in the
[contract](CONTRACT.md).

## Map

| Path | What it is | Runs on |
|---|---|---|
| `schema/` | Bundle and manifest rules. The only validator; the Studio, the deploy script and `hmi-install` all call it | host and panel |
| `daemon/` | `tagsim.py` (bench simulator), `plc_sim.py`, and `hmi_hwd.py`, the Python hardware daemon | host, panel fallback |
| `ui/` | Design tokens, the Studio's Qt styling (`python/`), the QML widget kit (`qml/Shadcn/`) | host |
| `designer/` | The design itself: model, widget registry, canvas, layout compiler, QML generator, code IDE | host |
| `tools/hmi_deployer/` | The Studio application: main window, AI Design tab, simulation, SSH, deploy | host |
| `native/hmi-ui/` | The panel runtime (C + LVGL). Also renders the Studio's previews | panel and host |
| `native/hmi-hwd/` | The hardware daemon (C) | panel |
| `deploy/`, `target/`, `yocto/` | Provisioning, the installer and units, the image layer | host and panel |

`main.py` starts `tools/hmi_deployer/app.py`.

### Legacy, still needed

| Path | Why it is still here |
|---|---|
| `gui/hmi_loader/tagengine.py` | Live previews of QML bundles import it. The rest of `gui/` is not provisioned |
| `native/hmi-gui/` | The Qt loader. Its launcher and unit (`target/`) are used when a PySide bundle is deployed |
| `daemon/hmi_hwd.py` | `hmi-hwd-launch` falls back to it when the native daemon is absent |

New behaviour goes into the C runtimes first. If a change also applies to a
legacy twin, say in the commit whether the twin was changed.

## Dependency rules

```
tools  ->  designer  ->  ui, schema, daemon
```

An arrow may skip a level (`tools -> schema`), never point back. `ui`, `schema`
and `daemon` import none of the others. `designer/model` and
`designer/generators` do not import Qt.

An import inside a function is still a dependency. If `designer` needs
something from `tools`, the thing is in the wrong place: move it down.

`tests/test_architecture.py` checks these rules, and holds a line ceiling for
each oversized file. Ceilings only go down.

## Adding a feature to the main window

`MainWindow` is the shell: modes, layout and connection state. Do not add
a feature to it as a group of `_methods`. Follow
`tools/hmi_deployer/panel_log.py`:

- a `QWidget` that builds its own controls and owns its state and its workers;
- what it needs from the window comes in through the constructor, as a callable;
- what it has to say goes out as a signal;
- it has a `stop()` that the window calls when it closes;
- its test builds the widget alone, without a `MainWindow`.

Code with no widgets in it (commands, parsers, formatters) goes in a plain
module, as in `panel_probe.py`.

### The deploy sequence

| Module | Holds |
|---|---|
| `deploy_flow.py` | `DeployFlow`: the order of the steps, and the state of one attempt |
| `qt_deploy.py` | The extra first stage for PySide bundles, mixed into `DeployFlow` |
| `deploy_progress.py` | `DeployProgress`: the steps, the bar and the stage line |
| `panel_transport.py` | `PanelTransport`: runs SSH commands and uploads, owns their threads |

The window checks that the project may be deployed, calls `deploy.start()`, and
listens. Anything that sends a command to the panel goes through
`self.transport`. `tests/test_deploy_flow.py` drives a whole deploy with a fake
transport.

## Adding a widget

A widget is drawn three times (QML, C, canvas painter) and described once, in
the registry.

1. `designer/palette/widget_registry.py`: type, properties, defaults, bindable
   properties. Everything else follows from this entry.
2. `ui/qml/Shadcn/ShName.qml`, and a line in `ui/qml/Shadcn/qmldir`.
3. `native/hmi-ui/src/widgets/w_shname.c`, declared and registered in `kit.c`.
4. `python native/hmi-ui/schema/gen_schema.py`. Never edit `kit_schema.*`.
5. A painter in `designer/canvas/*_previews.py`.
6. Cases in `tests/hmi_ui/test_widget_parity.py` (QML against C) and
   `native/hmi-ui/tests/test_widgets.c`.

Only if AI Design should place it: `designer/layout/compiler.py` and `fit.py`,
and the prompt in `tools/hmi_deployer/ai_generator.py`. Only if the simulator
should drive it: the type sets in `daemon/tagsim.py`.

## Tests

`python tests/run_all.py` runs everything; `python -m unittest tests.test_name`
runs one module. Tests that build a `MainWindow` use the real
`MIL-HMI/Deployer` settings, so do not run two of those at once. A skipped test
fails CI unless it is on the allowed list in `.github/workflows/ci.yml`.
