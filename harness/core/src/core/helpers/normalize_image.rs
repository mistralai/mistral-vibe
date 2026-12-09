//! Normalizes an image to a size model providers accept.

use std::io::Cursor;

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use image::codecs::jpeg::JpegEncoder;
use image::imageops::FilterType;
use image::metadata::Orientation;
use image::{DynamicImage, ImageDecoder, ImageError, ImageFormat, ImageReader, RgbImage};

/// The longest image side, in pixels, kept in history.
///
/// Mistral models read at most a 1540 px side: they cut an image into 28 px
/// cells, at most 55 rows of 55 image tokens. Providers downsize a larger
/// image before their models read it, so more pixels add bytes and give the
/// model nothing. Every byte of history is also kept in the saved Session
/// state, which a host may cap, such as Temporal's payload limit on the state
/// a Session carries across continue-as-new.
///
/// Some providers also refuse a whole request that holds a larger image, and
/// the image would stay in history.
pub(crate) const MAX_IMAGE_SIDE_PX: u32 = 1540;

/// The most base64 data, in bytes, one image keeps in history.
pub(crate) const MAX_IMAGE_BASE64_BYTES: usize = 5 * 1024 * 1024;

/// The most pixels an image may have to be decoded and shrunk. Decoding and
/// shrinking a larger one would take more memory than a Session should.
const MAX_DECODED_PIXELS: u64 = 64_000_000;

/// The JPEG qualities tried, in order.
const JPEG_QUALITIES: [u8; 4] = [85, 70, 55, 40];

/// What history keeps for an image. `D` holds the image's data: base64 text
/// for a history image, raw bytes for `normalize_image_bytes`.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NormalizedImage<D = String> {
    /// The image as it is: within the limits, or small enough although its
    /// format or size cannot be read.
    Unchanged,
    /// The image shrunk within the limits, keeping its aspect ratio and
    /// orientation.
    Replaced { data: D, mime_type: &'static str },
    /// The image is over the limits and cannot be brought within them.
    Omitted,
    /// The data starts as an image in a format the crate reads, but its header,
    /// or its pixels when it is shrunk, are corrupt or cut off: a provider
    /// refuses every request that holds it.
    Invalid,
}

/// Normalizes the base64 image `data` to at most `MAX_IMAGE_SIDE_PX` on its
/// longest side and `MAX_IMAGE_BASE64_BYTES` of base64 data; see
/// `normalize_image_bytes`.
pub(crate) fn normalize_image(data: &str) -> NormalizedImage {
    let Ok(bytes) = STANDARD.decode(data) else {
        return unreadable(data.len() <= MAX_IMAGE_BASE64_BYTES);
    };
    match normalize_image_bytes(&bytes) {
        NormalizedImage::Unchanged => NormalizedImage::Unchanged,
        NormalizedImage::Replaced { data, mime_type } => NormalizedImage::Replaced {
            data: STANDARD.encode(data),
            mime_type,
        },
        NormalizedImage::Omitted => NormalizedImage::Omitted,
        NormalizedImage::Invalid => NormalizedImage::Invalid,
    }
}

/// Normalizes the image `bytes` to at most `MAX_IMAGE_SIDE_PX` on its longest
/// side and `MAX_IMAGE_BASE64_BYTES` once base64-encoded. A Runtime uses it,
/// through the Python binding, on image bytes it puts in a completion itself,
/// so they meet the same limits as an image in history.
///
/// A PNG, JPEG, GIF or WebP image over a limit is decoded, shrunk to fit the
/// side limit, and encoded as a JPEG at decreasing quality when it was a JPEG;
/// otherwise as a PNG, or as such a JPEG when the PNG is too large. An image
/// over `MAX_DECODED_PIXELS` is omitted without being decoded. Bytes in no
/// format the crate reads are kept while they fit, as the provider may take
/// them; bytes in such a format whose header, or whose pixels when shrunk,
/// are corrupt or cut off are `Invalid`.
pub(crate) fn normalize_image_bytes(bytes: &[u8]) -> NormalizedImage<Vec<u8>> {
    let fits_bytes = fits_base64_limit(bytes.len());
    let reader = || ImageReader::new(Cursor::new(bytes)).with_guessed_format();
    let Ok(guessed) = reader() else {
        return unreadable(fits_bytes);
    };
    // Only the header is read: a full decode of a 1540x1000 image costs 6 to 20 ms on each
    // restore. An image with a valid header and broken pixel data reaches the provider,
    // and the rejected Turn replaces it with a note.
    let (width, height) = match guessed.into_dimensions() {
        Ok(dimensions) => dimensions,
        // A `Cursor` read fails only where the data ends: the header is cut off.
        // shortcut: the JPEG and GIF readers report rare JPEG kinds (hierarchical, 12-bit, an
        // unknown Adobe transform) and GIF blocks the gif crate refuses as `Decoding`, so
        // these files are omitted too; arithmetic and lossless JPEG are `Unsupported`, kept.
        Err(ImageError::Decoding(_) | ImageError::IoError(_)) => return NormalizedImage::Invalid,
        // A format, feature or size the crate does not read, which a provider may.
        Err(_) => return unreadable(fits_bytes),
    };
    let fits_side = width.max(height) <= MAX_IMAGE_SIDE_PX;
    if fits_side && fits_bytes {
        return NormalizedImage::Unchanged;
    }
    if u64::from(width) * u64::from(height) > MAX_DECODED_PIXELS {
        return NormalizedImage::Omitted;
    }
    let Ok(reader) = reader() else {
        return NormalizedImage::Omitted;
    };
    let was_jpeg = reader.format() == Some(ImageFormat::Jpeg);
    let image = match decode_upright(reader) {
        Ok(image) => image,
        Err(ImageError::Decoding(_) | ImageError::IoError(_)) => return NormalizedImage::Invalid,
        Err(_) => return NormalizedImage::Omitted,
    };
    let image = if fits_side {
        image
    } else {
        image.resize(MAX_IMAGE_SIDE_PX, MAX_IMAGE_SIDE_PX, FilterType::Triangle)
    };
    if !was_jpeg && let Some(data) = encoded_png(&image) {
        return NormalizedImage::Replaced {
            data,
            mime_type: "image/png",
        };
    }
    let rgb = image.to_rgb8();
    JPEG_QUALITIES
        .iter()
        .find_map(|quality| encoded_jpeg(&rgb, *quality))
        .map_or(NormalizedImage::Omitted, |data| NormalizedImage::Replaced {
            data,
            mime_type: "image/jpeg",
        })
}

fn unreadable<D>(fits_bytes: bool) -> NormalizedImage<D> {
    if fits_bytes {
        NormalizedImage::Unchanged
    } else {
        NormalizedImage::Omitted
    }
}

/// Whether `len` bytes stay within `MAX_IMAGE_BASE64_BYTES` once
/// base64-encoded.
fn fits_base64_limit(len: usize) -> bool {
    base64::encoded_len(len, true).is_some_and(|encoded| encoded <= MAX_IMAGE_BASE64_BYTES)
}

/// Decodes the image and turns it as its EXIF orientation says, which the
/// normalized copy does not carry.
fn decode_upright(reader: ImageReader<Cursor<&[u8]>>) -> image::ImageResult<DynamicImage> {
    let mut decoder = reader.into_decoder()?;
    let orientation = decoder.orientation().unwrap_or(Orientation::NoTransforms);
    let mut image = DynamicImage::from_decoder(decoder)?;
    image.apply_orientation(orientation);
    Ok(image)
}

fn encoded_png(image: &DynamicImage) -> Option<Vec<u8>> {
    let mut encoded = Vec::new();
    image
        .write_to(&mut Cursor::new(&mut encoded), ImageFormat::Png)
        .ok()?;
    within_limit(encoded)
}

fn encoded_jpeg(image: &RgbImage, quality: u8) -> Option<Vec<u8>> {
    let mut encoded = Vec::new();
    image
        .write_with_encoder(JpegEncoder::new_with_quality(&mut encoded, quality))
        .ok()?;
    within_limit(encoded)
}

fn within_limit(encoded: Vec<u8>) -> Option<Vec<u8>> {
    fits_base64_limit(encoded.len()).then_some(encoded)
}

#[cfg(test)]
mod tests {
    use image::GrayImage;

    use super::*;

    fn png(width: u32, height: u32) -> Vec<u8> {
        let mut bytes = Vec::new();
        GrayImage::new(width, height)
            .write_to(&mut Cursor::new(&mut bytes), ImageFormat::Png)
            .expect("the test image encodes");
        bytes
    }

    ///
    /// *Prepare*: Image bytes within the limits, over the side limit, PNG
    /// magic bytes over junk, and unreadable bytes under and over the size
    /// limit.
    /// *Do*: Normalize each as bytes and as base64 data.
    /// *Assert*: Both give the same outcome: the image within the limits and
    /// the small unreadable one stay unchanged, the large one is shrunk to
    /// 1540 px, the junk PNG is invalid, and the large unreadable one is
    /// omitted.
    ///
    #[test]
    fn bytes_are_normalized_as_base64_data_is() {
        // Prepare
        let small = png(10, 10);
        let large = png(3000, 100);
        let invalid = b"\x89PNG\r\n\x1a\nnot an image".to_vec();
        let unreadable = b"not an image".to_vec();
        let too_large_to_read = vec![0; MAX_IMAGE_BASE64_BYTES];

        // Do
        let as_bytes = [&small, &large, &invalid, &unreadable, &too_large_to_read]
            .map(|bytes| normalize_image_bytes(bytes));
        let as_base64 = [&small, &large, &invalid, &unreadable, &too_large_to_read]
            .map(|bytes| normalize_image(&STANDARD.encode(bytes)));

        // Assert
        let [small, large, invalid, unreadable, too_large_to_read] = as_bytes;
        assert_eq!(small, NormalizedImage::Unchanged);
        assert_eq!(invalid, NormalizedImage::Invalid);
        assert_eq!(unreadable, NormalizedImage::Unchanged);
        assert_eq!(too_large_to_read, NormalizedImage::Omitted);
        let NormalizedImage::Replaced { data, mime_type } = large else {
            panic!("a large image is shrunk, not {large:?}");
        };
        assert_eq!(mime_type, "image/png");
        let dimensions = ImageReader::new(Cursor::new(&data))
            .with_guessed_format()
            .expect("the shrunk image format is readable")
            .into_dimensions()
            .expect("the shrunk image size is readable");
        assert_eq!(dimensions, (1540, 51));
        assert_eq!(
            as_base64,
            [
                NormalizedImage::Unchanged,
                NormalizedImage::Replaced {
                    data: STANDARD.encode(&data),
                    mime_type: "image/png",
                },
                NormalizedImage::Invalid,
                NormalizedImage::Unchanged,
                NormalizedImage::Omitted,
            ]
        );
    }
}
