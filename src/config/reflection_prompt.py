"""Resolve exactly one localized reflection instruction for runtime, previews and authoring."""
from src.config.prompt_loader import get_prompt, render


def overrides(config):
    data = (config or {}).get("system_prompts")
    if not isinstance(data, dict):
        return {}
    return {lang: data[lang].strip() for lang in ("zh", "en")
            if isinstance(data.get(lang), str) and data[lang].strip()}


def resolve(global_config, profile, locale):
    lang = "en" if locale == "en" else "zh"
    local = overrides((profile or {}).get("reflection_config"))
    shared = overrides(global_config)
    default = get_prompt("reflection.system_prompt", locale=lang).strip()
    return dict(default=default, shared=shared.get(lang, ""), personal=local.get(lang, ""),
                effective=local.get(lang) or shared.get(lang) or default,
                source="personal" if lang in local else "shared" if lang in shared else "default")


def system_text(persona_name, locale, instruction, notes=None, ase=None):
    context = render("reflection.notes_section", locale=locale,
                     notes_text="\n".join(f"- {n}" for n in notes)) if notes else ""
    threshold = render("reflection.ase_section", locale=locale,
                       mode_name=ase.get("mode_name", "medium"),
                       threshold=ase.get("urgency_threshold", 0.35)) if ase else ""
    return render("reflection.system_base", locale=locale, persona_name=persona_name,
                  system_prompt=instruction, notes_section=context, ase_section=threshold)


def authoring(global_config, locale):
    base = resolve(global_config, {}, locale)["effective"]
    guide = (
        "reflection_system_prompt：中文字符串。以以下系统自省正文为基础，写能独立替换它的完整指令。"
        "体现角色的关注点与判断方式，保留篇幅要求。不要复述人设、编造经历、写示例独白、规定输出结构、工具或发言权限。"
        if locale == "zh" else
        "reflection_system_prompt: Write a complete replacement instruction in English based on the text below. "
        "Adapt its priorities to this character and preserve the length guidance. Do not repeat the persona, "
        "invent memories, write a sample thought, define JSON or change permissions."
    )
    return guide + "\n<reflection_default>\n" + base + "\n</reflection_default>\n"
