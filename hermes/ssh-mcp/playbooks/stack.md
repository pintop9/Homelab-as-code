STACK AND UPDATES (stack_info):
- "how is <service> set up?" / "which ports / folders does X use?" -> stack_info(check="compose", service="<name>")
- "what got updated?" / "did anything update last night?" -> stack_info(check="updates"); image ages -> check="images"
  (a container that broke right after an "updated" line was probably broken by that update)
- "any OS updates?" -> stack_info(check="apt") (suggest only, never run apt)
- "did my last merge deploy?" / "what version is the pi on?" -> stack_info(check="deploy")
