/// Single source of truth for game build metadata and the IPS32 hook table.
/// Included by `build.rs`, `nso_packer.rs`, and `src/rtld.rs`.
///
/// To add a new hook:
/// 1. Append a `HookSpec { rva, handler }` entry here.
/// 2. Implement `#[unsafe(no_mangle)] pub extern "C" fn <handler>(...)` calling `orig_tramp_<idx>`.
/// 3. Run `cargo build --release` — trampolines, `ORIG_TARGETS`, and IPS32 patch are generated automatically.

#[allow(dead_code)]
pub const MAIN_BUILD_ID: &str = "9A5144C4EDA665B124F9B7EFB7D6E5E3";
#[allow(dead_code)]
pub const NN_MAIN_RVA: usize = 0x00F3_B900;
#[allow(dead_code)]
pub const SUBSDK1_FROM_MAIN: i64 = 0x0BD8_0000;
#[allow(dead_code)]
pub const HOOK_ENTRY_BASE: i64 = 0x10;

#[allow(dead_code)]
pub struct HookSpec {
    pub rva: u32,
    pub handler: &'static str,
}

#[allow(dead_code)]
pub const HOOKS: &[HookSpec] = &[
    HookSpec { rva: 0x0544_F960, handler: "hook_text_asset_get_bytes" }, // 0: UnityEngine.TextAsset.get_bytes (QTable)
    HookSpec { rva: 0x0467_E030, handler: "hook_msg_dc55" },             // 1: MessageManager.<>c__DisplayClass55_0.<LoadFromAssetBundle>b__0
    HookSpec { rva: 0x0467_E1C0, handler: "hook_msg_dc56" },             // 2: MessageManager.<>c__DisplayClass56_0.<LoadFromAssetBundle>b__0
    HookSpec { rva: 0x0467_B980, handler: "hook_message_group_ctor" },   // 3: Message.MessageGroup..ctor
    HookSpec { rva: 0x0529_CD90, handler: "hook_tmp_read_font_def" },    // 4: TMPro.TMP_FontAsset.ReadFontAssetDefinition
];
