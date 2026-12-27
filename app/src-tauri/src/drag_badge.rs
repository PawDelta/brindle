//! While plain files are dragged over the main window, the dragged picture itself carries a small
//! green tile: a plus, or the count for several files, in place of the plus the Mac draws by the
//! mouse (macOS).
//!
//! The Mac draws its plus exactly while the destination answers Copy, so hiding it means
//! answering Generic. WebKit drops the same either way (it reads the source's mask, not the
//! answer), but the app dragged from is told the answer when the drag ends, and a web page reads
//! anything but Copy as a move or as nothing. So only plain file drags are touched ([`plain_files`]):
//! no web address, no promised file, from a source that allows Generic. Everything else, and
//! anything unclear, keeps WebKit's own answer and no tile, so there are never two.

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::ffi::c_void;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr::NonNull;
use std::rc::Rc;
use std::sync::OnceLock;

use block2::RcBlock;
use objc2::rc::Retained;
use objc2::runtime::{AnyClass, AnyObject, Bool, Imp, ProtocolObject, Sel};
use objc2::{msg_send, sel, AnyThread, ClassType};
use objc2_app_kit::{
    NSAffineTransformNSAppKitAdditions, NSAppearance, NSAppearanceCustomization, NSAppearanceNameAqua,
    NSAppearanceNameDarkAqua, NSBezierPath, NSColor, NSDragOperation, NSDraggingFormation, NSDraggingImageComponent,
    NSDraggingImageComponentIconKey, NSDraggingImageComponentLabelKey, NSDraggingInfo, NSDraggingItem,
    NSDraggingItemEnumerationOptions, NSEvent, NSFont, NSFontAttributeName, NSForegroundColorAttributeName,
    NSGraphicsContext, NSImage, NSPasteboardItem, NSStringDrawing, NSView,
};
use objc2_foundation::{ns_string, NSAffineTransform, NSArray, NSDictionary, NSInteger, NSPoint, NSRect, NSSize, NSString};
use objc2_quartz_core::CALayer;

/// Change this if Finder draws the last pasteboard item in front.
const FRONT_IS_LAST: bool = false;
/// The tile's side and ring thickness (points).
const TILE: TileSize = TileSize { side: 22.0, ring: 2.0 };
const SMALL_TILE: TileSize = TileSize { side: 13.0, ring: 1.0 };
/// How far the tile and its ring reach in over a picture big enough to spare it.
const OVER: f64 = 16.0;
/// Room between a small pile's count and the pointer: macOS can put the pile up to 9 points right of where it is set.
const POINTER_GAP: f64 = 10.0;
/// The component key that marks the tile among a dragged picture's parts.
const KEY: &str = "drag-badge";

/// What one item on the drag pasteboard offers.
pub struct Offer {
    pub types: Vec<String>,
    /// Its `public.url`, when it has one that can be read.
    pub url: Option<String>,
}

/// A type only a web page's drag (or a promised file) carries.
fn is_web_or_promise(kind: &str) -> bool {
    let kind = kind.to_ascii_lowercase();
    ["promise", "weburls", "webarchive", "web archive", "org.chromium", "org.mozilla"].iter().any(|m| kind.contains(m))
}

/// Whether the drag is nothing but files that exist already: every item a file URL, no web
/// address (nor one that can't be read) and no promise anywhere. `types` are the pasteboard's own.
pub fn plain_files(types: &[String], items: &[Offer]) -> bool {
    !items.is_empty()
        && !types.iter().any(|t| is_web_or_promise(t))
        && items.iter().all(|item| {
            item.types.iter().any(|t| t == "public.file-url")
                && !item.types.iter().any(|t| is_web_or_promise(t))
                && match item.url.as_deref() {
                    Some(url) => url.starts_with("file:"),
                    None => !item.types.iter().any(|t| t == "public.url"),
                }
        })
}

/// Whether the tile may stand in for the plus: WebKit takes a copy, the source allows the
/// answer that draws no plus, and the drag is plain files.
pub fn may_badge(webkit: NSDragOperation, source: NSDragOperation, plain: bool) -> bool {
    plain && webkit == NSDragOperation::Copy && source.contains(NSDragOperation::Generic)
}

/// What the tile says.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Mark {
    Plus,
    Count(usize),
}

pub fn mark(files: usize) -> Mark {
    if files > 1 {
        Mark::Count(files)
    } else {
        Mark::Plus
    }
}

#[derive(Clone, Copy)]
struct TileSize {
    side: f64,
    ring: f64,
}

impl TileSize {
    fn for_picture(picture: NSRect) -> Self {
        if picture.size.width <= 18.0 && picture.size.height <= 18.0 {
            SMALL_TILE
        } else {
            TILE
        }
    }

    fn outer(self, width: f64) -> NSSize {
        NSSize::new(width + 2.0 * self.ring, self.side + 2.0 * self.ring)
    }

    /// The tile and its ring overlap the picture's lower right corner (y upward).
    fn frame(self, picture: NSRect, width: f64) -> NSRect {
        let size = self.outer(width);
        let over_x = OVER.min(picture.size.width / 2.0);
        let over_y = OVER.min(picture.size.height / 2.0);
        // A wider tile (a long count) grows to the left.
        let x = picture.origin.x + picture.size.width - over_x + self.side - width;
        let y = picture.origin.y - (size.height - over_y);
        NSRect::new(NSPoint::new(x, y), size)
    }
}

type Parts = Retained<NSArray<NSDraggingImageComponent>>;

struct OriginalPicture {
    parts: Parts,
    /// Relative to the pointer so restoration follows the drag after it has moved.
    frame: Option<NSRect>,
}

/// The drag image changes to undo, indexed by the dragging item's pasteboard index.
#[derive(Default)]
struct Badge {
    formation: Option<NSDraggingFormation>,
    originals: HashMap<usize, OriginalPicture>,
}

/// The drag over the window now.
#[derive(Default)]
pub struct Drag {
    sequence: Option<NSInteger>,
    /// How many plain files it holds: none, for any other drag.
    files: usize,
    badge: Option<Badge>,
}

impl Drag {
    /// Touch the image only on a transition: updates come many times a second.
    fn show(&mut self, wanted: bool, add: impl FnOnce() -> Option<Badge>, remove: impl FnOnce(Badge)) -> bool {
        if wanted {
            if self.badge.is_none() {
                self.badge = add();
            }
        } else if let Some(badge) = self.badge.take() {
            remove(badge);
        }
        self.badge.is_some()
    }
}

fn is_tile(part: &NSDraggingImageComponent) -> bool {
    part.key().to_string() == KEY
}

/// A picture's parts while the tile shows: in a pile without its name, unless the name is all there is.
/// Keep the originals for restoration.
fn shown_parts(
    parts: &NSArray<NSDraggingImageComponent>,
    tile: Option<Retained<NSDraggingImageComponent>>,
    in_stack: bool,
) -> Parts {
    // SAFETY: AppKit's constant key for the name component.
    let label = unsafe { NSDraggingImageComponentLabelKey };
    let is_label = |part: &NSDraggingImageComponent| part.key().isEqualToString(label);
    let hide_label = in_stack && parts.iter().any(|part| !is_tile(&part) && !is_label(&part));
    let mut all: Vec<_> = parts
        .iter()
        .filter(|part| !is_tile(part) && !(hide_label && is_label(part)))
        .collect();
    all.extend(tile);
    NSArray::from_retained_slice(&all)
}

fn colour(rgb: u32) -> Retained<NSColor> {
    let part = |shift: u32| f64::from((rgb >> shift) & 0xff) / 255.0;
    NSColor::colorWithSRGBRed_green_blue_alpha(part(16), part(8), part(0), 1.0)
}

fn rounded(rect: NSRect, radius: f64) {
    NSBezierPath::bezierPathWithRoundedRect_xRadius_yRadius(rect, radius, radius).fill();
}

/// The tile's picture and its width: deep green, a light plus or count, and a ring of the
/// window's own canvas colour that cuts it out from the picture under it.
fn tile_image(mark: Mark, dark: bool, tile: TileSize) -> (Retained<NSImage>, f64) {
    let scale = tile.side / TILE.side;
    let ink = colour(0xf3f7f4);
    let font = NSFont::boldSystemFontOfSize(12.0 * scale);
    // SAFETY: AppKit's attribute names, with the object each takes.
    let attributes: Retained<NSDictionary<NSString, AnyObject>> = unsafe {
        NSDictionary::from_slices(
            &[NSFontAttributeName, NSForegroundColorAttributeName],
            &[&**font as &AnyObject, &**ink as &AnyObject],
        )
    };
    let label = match mark {
        Mark::Plus => None,
        Mark::Count(n) => Some(NSString::from_str(&n.to_string())),
    };
    // SAFETY: the attributes are the ones made above.
    let text = label.as_ref().map(|l| unsafe { l.sizeWithAttributes(Some(&attributes)) });
    let width = text.map_or(tile.side, |t| tile.side.max((t.width + 10.0 * scale).ceil()));
    let rim = colour(if dark { 0x0b110e } else { 0xf4f6f6 });
    let size = tile.outer(width);
    let radius = 7.0 * scale;
    let draw = RcBlock::new(move |bounds: NSRect| -> Bool {
        // Called by AppKit: nothing may unwind into it.
        let drawn = catch_unwind(AssertUnwindSafe(|| {
            rim.setFill();
            rounded(bounds, radius + tile.ring);
            colour(0x1b5a3c).setFill();
            rounded(NSRect::new(NSPoint::new(tile.ring, tile.ring), NSSize::new(width, tile.side)), radius);
            let (x, y) = (bounds.size.width / 2.0, bounds.size.height / 2.0);
            if let (Some(label), Some(text)) = (&label, text) {
                let at = NSPoint::new(x - text.width / 2.0, y - text.height / 2.0);
                // SAFETY: the attributes are the ones made above.
                unsafe { label.drawAtPoint_withAttributes(at, Some(&attributes)) };
            } else {
                ink.setFill();
                let half = 5.5 * scale;
                rounded(NSRect::new(NSPoint::new(x - half, y - scale), NSSize::new(2.0 * half, 2.0 * scale)), scale);
                rounded(NSRect::new(NSPoint::new(x - scale, y - half), NSSize::new(2.0 * scale, 2.0 * half)), scale);
            }
        }));
        Bool::new(drawn.is_ok())
    });
    (NSImage::imageWithSize_flipped_drawingHandler(size, false, &draw), width)
}

/// Give a dragged item these parts.
fn set_parts(item: &NSDraggingItem, parts: Parts) {
    let provider = RcBlock::new(move || -> NonNull<NSArray<NSDraggingImageComponent>> {
        // SAFETY: a retained array handed back autoreleased is never null.
        unsafe { NonNull::new_unchecked(Retained::autorelease_return(parts.clone())) }
    });
    // SAFETY: the block returns a valid array, as above.
    unsafe { item.setImageComponentsProvider(Some(&provider)) };
}

/// Run `each` on every dragged item, its frame in screen coordinates (y upward, as the
/// frames of its parts are).
fn each_item(info: &ProtocolObject<dyn NSDraggingInfo>, each: impl Fn(&NSDraggingItem, usize) + 'static) {
    let classes = NSArray::from_slice(&[NSPasteboardItem::class()]);
    let block = RcBlock::new(move |item: NonNull<NSDraggingItem>, index: NSInteger, _: NonNull<Bool>| {
        // Called by AppKit: nothing may unwind into it.
        let _ = catch_unwind(AssertUnwindSafe(|| {
            // SAFETY: AppKit hands a live item, for the length of the call.
            if let Ok(index) = usize::try_from(index) {
                each(unsafe { item.as_ref() }, index);
            }
        }));
    });
    // SAFETY: NSPasteboardItem reads from any pasteboard, and no search options are given.
    unsafe {
        info.enumerateDraggingItemsWithOptions_forView_classes_searchOptions_usingBlock(
            NSDraggingItemEnumerationOptions::empty(),
            None,
            &classes,
            &NSDictionary::new(),
            &block,
        );
    }
}

fn move_frame(frame: NSRect, dx: f64, dy: f64) -> NSRect {
    NSRect::new(NSPoint::new(frame.origin.x + dx, frame.origin.y + dy), frame.size)
}

/// Place the visible picture, which can be offset inside its item (for example above a name).
fn pile_frame(pointer: NSPoint, picture: NSRect, slot: usize) -> NSRect {
    let step = (picture.size.width.min(picture.size.height) / 6.0).clamp(2.0, 8.0);
    let (x, y) = match slot {
        1 => (step, step),
        2 => (-step, step),
        _ => (0.0, 0.0),
    };
    let origin = NSPoint::new(
        pointer.x + x - picture.origin.x - picture.size.width / 2.0,
        pointer.y + y - picture.origin.y - picture.size.height / 2.0,
    );
    NSRect::new(origin, picture.size)
}

/// How far left a small-tile pile must move so the count clears the mouse arrow.
fn small_pile_shift(pointer: NSPoint, picture: NSRect, files: usize) -> f64 {
    if files <= 1 {
        return 0.0;
    }
    let tile = TileSize::for_picture(picture);
    if tile.side != SMALL_TILE.side {
        return 0.0;
    }
    let frame = pile_frame(pointer, picture, 0);
    let over_x = OVER.min(picture.size.width / 2.0);
    let right_edge =
        frame.origin.x + picture.origin.x + picture.size.width - over_x + tile.side + 2.0 * tile.ring;
    (right_edge + POINTER_GAP - pointer.x).max(0.0)
}

/// Render one of the back pictures from the contents supplied by the dragging source.
fn tilted_picture(part: &NSDraggingImageComponent, degrees: f64) -> Option<Retained<NSDraggingImageComponent>> {
    let contents = part.contents()?;
    let size = part.frame().size;
    if size.width <= 0.0 || size.height <= 0.0 {
        return None;
    }
    let (sin, cos) = degrees.to_radians().sin_cos();
    let canvas = NSSize::new(
        (size.width * cos + size.height * sin.abs()).ceil(),
        (size.height * cos + size.width * sin.abs()).ceil(),
    );
    let draw = RcBlock::new(move |bounds: NSRect| -> Bool {
        NSGraphicsContext::saveGraphicsState_class();
        let drawn = catch_unwind(AssertUnwindSafe(|| {
            let transform = NSAffineTransform::new();
            transform.translateXBy_yBy(bounds.size.width / 2.0, bounds.size.height / 2.0);
            transform.rotateByDegrees(degrees);
            transform.translateXBy_yBy(-size.width / 2.0, -size.height / 2.0);
            transform.concat();
            let rect = NSRect::new(NSPoint::ZERO, size);
            if let Some(image) = contents.downcast_ref::<NSImage>() {
                image.drawInRect(rect);
            } else if let Some(context) = NSGraphicsContext::currentContext() {
                let layer = CALayer::layer();
                layer.setBounds(rect);
                // SAFETY: the drag component supplies contents for a CALayer.
                unsafe { layer.setContents(Some(&contents)) };
                layer.renderInContext(&context.CGContext());
            }
        }));
        NSGraphicsContext::restoreGraphicsState_class();
        Bool::new(drawn.is_ok())
    });
    let image = NSImage::imageWithSize_flipped_drawingHandler(canvas, false, &draw);
    let turned = NSDraggingImageComponent::initWithKey(
        NSDraggingImageComponent::alloc(),
        ns_string!("drag-pile-tilted-picture"),
    );
    turned.setFrame(NSRect::new(NSPoint::ZERO, canvas));
    // SAFETY: a layer takes an NSImage as its contents.
    unsafe { turned.setContents(Some(&image)) };
    Some(turned)
}

/// An item's icon, and the frame of its visible picture: the icon's, or the whole item's without one.
fn icon_and_picture(
    item: &NSDraggingItem,
    parts: &NSArray<NSDraggingImageComponent>,
) -> (Option<Retained<NSDraggingImageComponent>>, NSRect) {
    // SAFETY: AppKit's constant key.
    let key = unsafe { NSDraggingImageComponentIconKey };
    let icon = parts.iter().find(|part| part.key().isEqualToString(key));
    let picture =
        icon.as_ref().map_or_else(|| NSRect::new(NSPoint::ZERO, item.draggingFrame().size), |part| part.frame());
    (icon, picture)
}

/// Put the tile on the front picture, and gather several files into a pile without their names.
fn add_tile(info: &ProtocolObject<dyn NSDraggingInfo>, files: usize, dark: bool) -> Option<Badge> {
    let in_stack = files > 1;
    let front = if FRONT_IS_LAST { files - 1 } else { 0 };
    let pointer = NSEvent::mouseLocation();
    let previous_formation = info.draggingFormation();
    // The front picture decides how far the whole pile moves, so it is read before any is placed.
    let shift = Rc::new(Cell::new(0.0));
    if in_stack {
        let found = shift.clone();
        each_item(info, move |item, index| {
            if index == front {
                if let Some(parts) = item.imageComponents() {
                    found.set(small_pile_shift(pointer, icon_and_picture(item, &parts).1, files));
                }
            }
        });
    }
    let shift = shift.get();
    let added = Rc::new(Cell::new(false));
    let originals = Rc::new(RefCell::new(HashMap::new()));
    let saved = originals.clone();
    let tiled = added.clone();
    each_item(info, move |item, index| {
        if index >= files {
            return;
        }
        let Some(parts) = item.imageComponents() else {
            return;
        };
        let frame = item.draggingFrame();
        let original_frame = in_stack.then(|| move_frame(frame, -pointer.x, -pointer.y));
        let slot = index.abs_diff(front);
        if slot > 2 {
            saved.borrow_mut().insert(index, OriginalPicture { parts, frame: None });
            set_parts(item, NSArray::new());
            return;
        }
        let (icon, picture) = icon_and_picture(item, &parts);
        let (shown, picture) = if slot == 0 {
            // Replacing an unreadable picture with a tile alone would lose the picture.
            if !parts.iter().any(|part| !is_tile(&part)) {
                return;
            }
            let size = TileSize::for_picture(picture);
            let (image, width) = tile_image(mark(files), dark, size);
            let tile = NSDraggingImageComponent::initWithKey(NSDraggingImageComponent::alloc(), ns_string!("drag-badge"));
            tile.setFrame(size.frame(picture, width));
            // SAFETY: a layer takes an NSImage as its contents.
            unsafe { tile.setContents(Some(&image)) };
            (shown_parts(&parts, Some(tile), in_stack), picture)
        } else if let Some(turned) = icon.as_ref().and_then(|icon| tilted_picture(icon, if slot == 1 { 7.0 } else { -9.0 })) {
            let picture = turned.frame();
            (NSArray::from_retained_slice(&[turned]), picture)
        } else {
            (shown_parts(&parts, None, true), picture)
        };
        if in_stack {
            item.setDraggingFrame(move_frame(pile_frame(pointer, picture, slot), -shift, 0.0));
        }
        saved.borrow_mut().insert(index, OriginalPicture { parts, frame: original_frame });
        set_parts(item, shown);
        if index == front {
            tiled.set(true);
        }
    });
    let mut badge = Badge { formation: None, originals: originals.take() };
    if !added.get() {
        remove_tile(info, badge);
        return None;
    }
    if in_stack && previous_formation != NSDraggingFormation::None {
        // AppKit uses the explicit dragging frames in this formation.
        badge.formation = Some(previous_formation);
        info.setDraggingFormation(NSDraggingFormation::None);
    }
    Some(badge)
}

/// Restore the source's pictures, including parts omitted from the stack.
fn remove_tile(info: &ProtocolObject<dyn NSDraggingInfo>, badge: Badge) {
    if !badge.originals.is_empty() {
        let pointer = NSEvent::mouseLocation();
        each_item(info, move |item, index| {
            if let Some(original) = badge.originals.get(&index) {
                if let Some(frame) = original.frame {
                    item.setDraggingFrame(move_frame(frame, pointer.x, pointer.y));
                }
                set_parts(item, original.parts.clone());
            }
        });
    }
    if let Some(formation) = badge.formation {
        info.setDraggingFormation(formation);
    }
}

/// How many plain files the drag's pasteboard holds: none unless it is nothing else.
fn count_plain_files(info: &ProtocolObject<dyn NSDraggingInfo>) -> usize {
    let board = info.draggingPasteboard();
    let types: Vec<String> = board.types().map_or_else(Vec::new, |t| t.iter().map(|t| t.to_string()).collect());
    let items: Vec<Offer> = board.pasteboardItems().map_or_else(Vec::new, |items| {
        items
            .iter()
            .map(|item| Offer {
                types: item.types().iter().map(|t| t.to_string()).collect(),
                url: item.stringForType(ns_string!("public.url")).map(|u| u.to_string()),
            })
            .collect()
    });
    if plain_files(&types, &items) {
        items.len()
    } else {
        0
    }
}

fn is_dark(view: &NSView) -> bool {
    let appearance: Retained<NSAppearance> = view.effectiveAppearance();
    // SAFETY: AppKit's constant names.
    let names = unsafe { NSArray::from_slice(&[NSAppearanceNameAqua, NSAppearanceNameDarkAqua]) };
    appearance
        .bestMatchFromAppearancesWithNames(&names)
        // SAFETY: as above.
        .is_some_and(|name| name.isEqualToString(unsafe { NSAppearanceNameDarkAqua }))
}

thread_local! {
    /// AppKit's dragging calls all come on the main thread.
    static DRAG: RefCell<Drag> = RefCell::default();
}

/// The answer to give for an update WebKit answered `webkit`. `dark`: whether the view is.
fn update(dark: impl FnOnce() -> bool, info: &ProtocolObject<dyn NSDraggingInfo>, webkit: NSDragOperation) -> NSDragOperation {
    DRAG.with_borrow_mut(|drag| {
        let sequence = Some(info.draggingSequenceNumber());
        if drag.sequence != sequence {
            *drag = Drag { sequence, files: count_plain_files(info), badge: None };
        }
        let files = drag.files;
        let wanted = may_badge(webkit, info.draggingSourceOperationMask(), files > 0);
        let tiled = drag.show(wanted, || add_tile(info, files, dark()), |badge| remove_tile(info, badge));
        if !tiled {
            return webkit;
        }
        // The tile says how many: the Mac's own count by the mouse would be a second one. WebKit
        // sets this again on every update, so it comes back with WebKit's answer.
        if files > 1 {
            info.setNumberOfValidItemsForDrop(1);
        }
        NSDragOperation::Generic
    })
}

/// The drag left, or was dropped. `restore` where the picture travels on: out of the window,
/// or sliding back from a refused drop.
fn done(info: &ProtocolObject<dyn NSDraggingInfo>, restore: bool) {
    DRAG.with_borrow_mut(|drag| {
        if drag.sequence != Some(info.draggingSequenceNumber()) {
            return;
        }
        if let Some(badge) = std::mem::take(drag).badge.filter(|_| restore) {
            remove_tile(info, badge);
        }
    });
}

type Info = *mut ProtocolObject<dyn NSDraggingInfo>;
type Answer = unsafe extern "C-unwind" fn(*mut NSView, Sel, Info) -> NSDragOperation;
type Leave = unsafe extern "C-unwind" fn(*mut NSView, Sel, Info);
type Perform = unsafe extern "C-unwind" fn(*mut NSView, Sel, Info) -> Bool;

/// The one hooked webview, and the methods it had.
struct Hook {
    view: usize,
    entered: Answer,
    updated: Answer,
    exited: Leave,
    perform: Perform,
}

static HOOK: OnceLock<Hook> = OnceLock::new();

/// The original first, always: then, for the hooked webview alone, this module's answer.
/// A panic here stops here, and WebKit's answer stands.
unsafe fn answer(original: Answer, this: *mut NSView, cmd: Sel, info: Info) -> NSDragOperation {
    let webkit = original(this, cmd, info);
    if HOOK.get().is_none_or(|hook| hook.view != this as usize) {
        return webkit;
    }
    catch_unwind(AssertUnwindSafe(|| match (this.as_ref(), info.as_ref()) {
        (Some(view), Some(info)) => update(|| is_dark(view), info, webkit),
        _ => webkit,
    }))
    .unwrap_or(webkit)
}

unsafe fn after(this: *mut NSView, info: Info, restore: bool) {
    if HOOK.get().is_some_and(|hook| hook.view == this as usize) {
        let _ = catch_unwind(AssertUnwindSafe(|| {
            if let Some(info) = info.as_ref() {
                done(info, restore);
            }
        }));
    }
}

// Each runs only once installed, so HOOK is set; without it there is no original to call.
unsafe extern "C-unwind" fn entered(this: *mut NSView, cmd: Sel, info: Info) -> NSDragOperation {
    HOOK.get().map_or(NSDragOperation::None, |hook| answer(hook.entered, this, cmd, info))
}

unsafe extern "C-unwind" fn updated(this: *mut NSView, cmd: Sel, info: Info) -> NSDragOperation {
    HOOK.get().map_or(NSDragOperation::None, |hook| answer(hook.updated, this, cmd, info))
}

unsafe extern "C-unwind" fn exited(this: *mut NSView, cmd: Sel, info: Info) {
    if let Some(hook) = HOOK.get() {
        (hook.exited)(this, cmd, info);
        after(this, info, true);
    }
}

unsafe extern "C-unwind" fn perform(this: *mut NSView, cmd: Sel, info: Info) -> Bool {
    let Some(hook) = HOOK.get() else { return Bool::NO };
    let taken = (hook.perform)(this, cmd, info);
    after(this, info, !taken.as_bool());
    taken
}

/// Hook the drags of this one webview, once.
///
/// # Safety
///
/// `view` is a live WKWebView that outlives the process's drags, and this is the main thread.
pub unsafe fn install(view: *mut c_void) -> Result<(), &'static str> {
    let Some(object) = view.cast::<AnyObject>().as_ref() else { return Err("no webview") };
    // `-class`, not the runtime's isa: an observed (KVO) view reports the class it was made of.
    let class: &AnyClass = msg_send![object, class];
    let method = |sel: Sel| class.instance_method(sel).ok_or("the webview takes no drags");
    let entered_method = method(sel!(draggingEntered:))?;
    let updated_method = method(sel!(draggingUpdated:))?;
    let exited_method = method(sel!(draggingExited:))?;
    let perform_method = method(sel!(performDragOperation:))?;
    // SAFETY: each method has the signature AppKit declares for it, which the type spells.
    let hook = unsafe {
        Hook {
            view: view as usize,
            entered: std::mem::transmute::<Imp, Answer>(entered_method.implementation()),
            updated: std::mem::transmute::<Imp, Answer>(updated_method.implementation()),
            exited: std::mem::transmute::<Imp, Leave>(exited_method.implementation()),
            perform: std::mem::transmute::<Imp, Perform>(perform_method.implementation()),
        }
    };
    HOOK.set(hook).map_err(|_| "a webview's drags are hooked already")?;
    let replacements = [
        (sel!(draggingEntered:), entered_method, std::mem::transmute::<Answer, Imp>(entered)),
        (sel!(draggingUpdated:), updated_method, std::mem::transmute::<Answer, Imp>(updated)),
        (sel!(draggingExited:), exited_method, std::mem::transmute::<Leave, Imp>(exited)),
        (sel!(performDragOperation:), perform_method, std::mem::transmute::<Perform, Imp>(perform)),
    ];
    for (sel, method, imp) in replacements {
        // SAFETY: the replacement has the method's signature, and its type encoding is kept.
        // Adding to `class` what it only inherits leaves the superclass as it was.
        unsafe {
            objc2::ffi::class_replaceMethod(
                std::ptr::from_ref(class).cast_mut(),
                sel,
                imp,
                objc2::ffi::method_getTypeEncoding(method),
            );
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use block2::DynBlock;
    use objc2::{define_class, DefinedClass};
    use objc2_app_kit::NSPasteboard;
    use objc2_foundation::NSObject;

    struct Dragged {
        board: Retained<NSPasteboard>,
        items: Vec<Retained<NSDraggingItem>>,
        valid: Cell<NSInteger>,
    }

    define_class!(
        /// The drag AppKit would hand over: only what the badge asks of it.
        #[unsafe(super(NSObject))]
        #[ivars = Dragged]
        struct FakeDrag;

        impl FakeDrag {
            #[unsafe(method(draggingSequenceNumber))]
            fn sequence(&self) -> NSInteger {
                7
            }

            #[unsafe(method(draggingSourceOperationMask))]
            fn mask(&self) -> NSDragOperation {
                NSDragOperation::Copy | NSDragOperation::Generic
            }

            #[unsafe(method_id(draggingPasteboard))]
            fn board(&self) -> Retained<NSPasteboard> {
                self.ivars().board.clone()
            }

            #[unsafe(method(draggingFormation))]
            fn formation(&self) -> NSDraggingFormation {
                NSDraggingFormation::None
            }

            #[unsafe(method(setNumberOfValidItemsForDrop:))]
            fn set_valid(&self, valid: NSInteger) {
                self.ivars().valid.set(valid);
            }

            #[unsafe(method(enumerateDraggingItemsWithOptions:forView:classes:searchOptions:usingBlock:))]
            fn enumerate(
                &self,
                _: NSDraggingItemEnumerationOptions,
                _: Option<&NSView>,
                _: &AnyObject,
                _: &AnyObject,
                each: &DynBlock<dyn Fn(NonNull<NSDraggingItem>, NSInteger, NonNull<Bool>)>,
            ) {
                let mut stop = Bool::NO;
                for (index, item) in (0..).zip(&self.ivars().items) {
                    each.call((NonNull::from(&**item), index, NonNull::from(&mut stop)));
                }
            }
        }
    );

    fn part(key: &str) -> Retained<NSDraggingImageComponent> {
        NSDraggingImageComponent::initWithKey(NSDraggingImageComponent::alloc(), &NSString::from_str(key))
    }

    fn keys(parts: &NSArray<NSDraggingImageComponent>) -> Vec<String> {
        parts.iter().map(|p| p.key().to_string()).collect()
    }

    #[test]
    fn drag_badge_counts_dragged_files_on_the_front_picture_alone_and_leaves_no_trace() {
        let board = NSPasteboard::pasteboardWithUniqueName();
        let files: Vec<_> = (0..3)
            .map(|n| {
                let file = NSPasteboardItem::new();
                file.setString_forType(&NSString::from_str(&format!("file:///tmp/{n}.png")), ns_string!("public.file-url"));
                file
            })
            .collect();
        let writers: Vec<_> = files.iter().map(|file| ProtocolObject::from_ref(&**file)).collect();
        assert!(board.writeObjects(&NSArray::from_slice(&writers)));
        // SAFETY: AppKit's constant keys.
        let names = unsafe { [NSDraggingImageComponentIconKey, NSDraggingImageComponentLabelKey] }.map(|key| key.to_string());
        let items: Vec<_> = writers
            .iter()
            .map(|writer| {
                let item = NSDraggingItem::initWithPasteboardWriter(NSDraggingItem::alloc(), writer);
                item.setDraggingFrame(rect(0.0, 0.0, 300.0, 20.0));
                let parts = names.each_ref().map(|name| part(name));
                parts[0].setFrame(rect(0.0, 0.0, 16.0, 16.0));
                set_parts(&item, NSArray::from_retained_slice(&parts));
                item
            })
            .collect();
        let drag = FakeDrag::alloc().set_ivars(Dragged { board: board.clone(), items: items.clone(), valid: Cell::new(3) });
        // SAFETY: NSObject's plain init, and the fake answers every message the badge sends.
        let drag: Retained<FakeDrag> = unsafe { msg_send![super(drag), init] };
        let info = unsafe { &*Retained::as_ptr(&drag).cast::<ProtocolObject<dyn NSDraggingInfo>>() };
        let shown = || {
            // From the provider: outside a real drag, an item keeps the parts it first read.
            // SAFETY: set_parts' block returns a valid array.
            items.iter().map(|item| keys(unsafe { (*item.imageComponentsProvider()).call(()).as_ref() })).collect::<Vec<_>>()
        };
        let before = shown();

        for _ in 0..2 {
            assert_eq!(update(|| false, info, NSDragOperation::Copy), NSDragOperation::Generic);
            assert_eq!(shown()[0], [names[0].as_str(), KEY]);
            assert!(shown()[1..].iter().flatten().all(|key| key != KEY && *key != names[1]));
            assert_eq!(drag.ivars().valid.get(), 1, "the Mac's own count would be a second one");
        }

        done(info, true);
        assert_eq!(shown(), before);
        board.clearContents();
    }

    fn offer(types: &[&str], url: Option<&str>) -> Offer {
        Offer { types: types.iter().map(|t| t.to_string()).collect(), url: url.map(String::from) }
    }

    #[test]
    fn drag_badge_is_for_plain_files_only() {
        let file = || offer(&["public.file-url", "public.utf8-plain-text"], None);
        let cases = [
            ("a Finder file", vec![file()], true),
            ("several files", vec![file(), file()], true),
            ("a browser's image", vec![offer(&["public.file-url", "public.url"], Some("https://x.test/a.png"))], false),
            ("an address that can't be read", vec![offer(&["public.file-url", "public.url"], None)], false),
            ("a web page's list of addresses", vec![offer(&["public.file-url", "WebURLsWithTitlesPboardType"], None)], false),
            ("a promised file", vec![offer(&["public.file-url", "com.apple.pasteboard.promised-file-url"], None)], false),
            ("text, or an in-page drag", vec![offer(&["public.utf8-plain-text"], None)], false),
            ("a file beside something else", vec![file(), offer(&["public.utf8-plain-text"], None)], false),
            ("nothing", vec![], false),
        ];
        for (what, items, plain) in cases {
            assert_eq!(plain_files(&[], &items), plain, "{what}");
        }
        // A promise the pasteboard names for the whole drag counts too.
        assert!(!plain_files(&["Apple files promise pasteboard type".into()], &[file()]));
    }

    #[test]
    fn drag_badge_needs_a_copy_from_webkit_and_generic_from_the_source() {
        let both = NSDragOperation::Copy | NSDragOperation::Generic;
        assert!(may_badge(NSDragOperation::Copy, both, true));
        // A place that takes no files, or takes them some other way.
        assert!(!may_badge(NSDragOperation::None, both, true));
        assert!(!may_badge(NSDragOperation::Link, both | NSDragOperation::Link, true));
        // Answering what the source doesn't allow would refuse the drop (Option held).
        assert!(!may_badge(NSDragOperation::Copy, NSDragOperation::Copy, true));
        assert!(!may_badge(NSDragOperation::Copy, both, false));
    }

    #[test]
    fn drag_badge_is_a_plus_for_one_file_and_the_count_for_several() {
        assert_eq!(mark(1), Mark::Plus);
        assert_eq!(mark(3), Mark::Count(3));
    }

    fn rect(x: f64, y: f64, width: f64, height: f64) -> NSRect {
        NSRect::new(NSPoint::new(x, y), NSSize::new(width, height))
    }

    #[test]
    fn drag_badge_sits_on_the_lower_right_of_small_large_and_icon_sized_pictures() {
        let frame = |picture| {
            let size = TileSize::for_picture(picture);
            size.frame(picture, size.side)
        };
        // A photo and an icon: the same way in over the corner.
        assert_eq!(frame(rect(0.0, 0.0, 258.0, 194.0)), rect(242.0, -10.0, 26.0, 26.0));
        assert_eq!(frame(rect(0.0, 0.0, 64.0, 64.0)), rect(48.0, -10.0, 26.0, 26.0));
        // A list row's icon gets a smaller tile and keeps all but its corner.
        assert_eq!(frame(rect(0.0, 0.0, 16.0, 16.0)), rect(8.0, -7.0, 15.0, 15.0));
        // An icon set in from the item's origin (above its name).
        assert_eq!(frame(rect(20.0, 30.0, 64.0, 64.0)), rect(68.0, 20.0, 26.0, 26.0));
        // A long count grows leftwards.
        assert_eq!(TILE.frame(rect(0.0, 0.0, 64.0, 64.0), 30.0), rect(40.0, -10.0, 34.0, 26.0));
    }

    #[test]
    fn drag_badge_manual_pile_centers_the_icon_at_the_pointer_and_overlaps_the_back_pictures() {
        let pointer = NSPoint::new(100.0, 150.0);
        // Finder can offset an icon inside a wider item. Center the icon itself.
        let frame = pile_frame(pointer, rect(30.0, 5.0, 16.0, 16.0), 0);
        assert_eq!(frame, rect(62.0, 137.0, 16.0, 16.0));
        let back = pile_frame(pointer, rect(0.0, 0.0, 20.0, 20.0), 1);
        assert!(back.origin.x + back.size.width / 2.0 > pointer.x);
        assert!(back.origin.x < pointer.x && back.origin.y < pointer.y);
        let at_other_pointer = pile_frame(NSPoint::new(150.0, 140.0), rect(30.0, 5.0, 16.0, 16.0), 0);
        assert_eq!(at_other_pointer, move_frame(frame, 50.0, -10.0));
    }

    #[test]
    fn small_pile_clears_the_pointer() {
        let pointer = NSPoint::new(100.0, 150.0);
        let picture = rect(0.0, 0.0, 16.0, 16.0);
        let tile = TileSize::for_picture(picture);
        for count in [3usize, 128] {
            let frame = move_frame(pile_frame(pointer, picture, 0), -small_pile_shift(pointer, picture, count), 0.0);
            let (_, width) = tile_image(Mark::Count(count), false, tile);
            let tile_frame = tile.frame(
                NSRect::new(
                    NSPoint::new(frame.origin.x + picture.origin.x, frame.origin.y + picture.origin.y),
                    picture.size,
                ),
                width,
            );
            let right_edge = tile_frame.origin.x + tile_frame.size.width;
            assert!(right_edge <= pointer.x - 10.0, "count {count} right edge {right_edge} too near pointer {}", pointer.x);
        }

        let big = rect(0.0, 0.0, 64.0, 64.0);
        let centred = pile_frame(pointer, big, 0);
        let shifted = move_frame(pile_frame(pointer, big, 0), -small_pile_shift(pointer, big, 3), 0.0);
        assert_eq!(shifted, centred);
    }

    #[test]
    fn drag_badge_is_added_once_however_many_updates_come() {
        let mut drag = Drag::default();
        let asked = RefCell::new(Vec::new());
        let mut update = |wanted, works: bool| {
            drag.show(
                wanted,
                || {
                    asked.borrow_mut().push(true);
                    works.then(Badge::default)
                },
                |_| asked.borrow_mut().push(false),
            )
        };
        // No picture to put it on: not shown, so WebKit's answer stands.
        assert!(!update(true, false));
        assert!(update(true, true));
        assert!(update(true, true));
        assert!(!update(false, true));
        assert!(!update(false, true));
        assert_eq!(*asked.borrow(), [true, true, false]);
    }

    #[test]
    fn drag_badge_hides_only_stack_labels_and_keeps_the_original_parts() {
        let picture = NSArray::from_retained_slice(&[part("icon"), part("label"), part("custom")]);
        let once = shown_parts(&picture, Some(part(KEY)), true);
        let twice = shown_parts(&once, Some(part(KEY)), true);
        assert_eq!(keys(&twice), ["icon", "custom", KEY]);
        assert_eq!(keys(&shown_parts(&picture, None, true)), ["icon", "custom"]);
        assert_eq!(keys(&shown_parts(&picture, Some(part(KEY)), false)), ["icon", "label", "custom", KEY]);
        // An item that is nothing but its name keeps it: the count alone would be no picture.
        let named = NSArray::from_retained_slice(&[part("label")]);
        assert_eq!(keys(&shown_parts(&named, Some(part(KEY)), true)), ["label", KEY]);
        assert_eq!(keys(&shown_parts(&named, None, true)), ["label"]);
        // Restoration reuses the original array, including the name at its original position.
        assert_eq!(keys(&picture), ["icon", "label", "custom"]);
    }
}
