//! Normalizes an image to a size model providers accept.

use std::io::Cursor;

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use image::codecs::jpeg::JpegEncoder;
use image::imageops::FilterType;
use image::metadata::Orientation;
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, RgbImage};

/// The longest image side, in pixels, kept in history.
///
/// Some providers refuse a whole request that holds a larger image, and the
/// image would stay in history. 2000 px is a reasonable limit: providers
/// accept it, and they downsize larger images before their models read them.
pub(crate) const MAX_IMAGE_SIDE_PX: u32 = 2000;

/// The most base64 data, in bytes, one image keeps in history.
pub(crate) const MAX_IMAGE_BASE64_BYTES: usize = 5 * 1024 * 1024;

/// The most pixels an image may have to be decoded and shrunk. Decoding and
/// shrinking a larger one would take more memory than a Session should.
const MAX_DECODED_PIXELS: u64 = 64_000_000;

/// The JPEG qualities tried, in order.
const JPEG_QUALITIES: [u8; 4] = [85, 70, 55, 40];

/// What history keeps for an image.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NormalizedImage {
    /// The image as it is: within the limits, or small enough although its
    /// format or size cannot be read.
    Unchanged,
    /// The image shrunk within the limits, keeping its aspect ratio and
    /// orientation, as base64 data.
    Replaced {
        data: String,
        mime_type: &'static str,
    },
    /// The image is over the limits and cannot be brought within them.
    Omitted,
}

/// Normalizes the base64 image `data` to at most `MAX_IMAGE_SIDE_PX` on its
/// longest side and `MAX_IMAGE_BASE64_BYTES` of base64 data.
///
/// A PNG, JPEG, GIF or WebP image over a limit is decoded, shrunk to fit the
/// side limit, and encoded as a JPEG at decreasing quality when it was a JPEG;
/// otherwise as a PNG, or as such a JPEG when the PNG is too large. An image
/// over `MAX_DECODED_PIXELS` is omitted without being decoded.
pub(crate) fn normalize_image(data: &str) -> NormalizedImage {
    let fits_bytes = data.len() <= MAX_IMAGE_BASE64_BYTES;
    let Ok(bytes) = STANDARD.decode(data) else {
        return unreadable(fits_bytes);
    };
    let reader = || ImageReader::new(Cursor::new(bytes.as_slice())).with_guessed_format();
    let Ok(Ok((width, height))) = reader().map(ImageReader::into_dimensions) else {
        return unreadable(fits_bytes);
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
    let Ok(image) = decode_upright(reader) else {
        return NormalizedImage::Omitted;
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

fn unreadable(fits_bytes: bool) -> NormalizedImage {
    if fits_bytes {
        NormalizedImage::Unchanged
    } else {
        NormalizedImage::Omitted
    }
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

fn encoded_png(image: &DynamicImage) -> Option<String> {
    let mut encoded = Vec::new();
    image
        .write_to(&mut Cursor::new(&mut encoded), ImageFormat::Png)
        .ok()?;
    within_limit(encoded)
}

fn encoded_jpeg(image: &RgbImage, quality: u8) -> Option<String> {
    let mut encoded = Vec::new();
    image
        .write_with_encoder(JpegEncoder::new_with_quality(&mut encoded, quality))
        .ok()?;
    within_limit(encoded)
}

fn within_limit(encoded: Vec<u8>) -> Option<String> {
    let data = STANDARD.encode(encoded);
    (data.len() <= MAX_IMAGE_BASE64_BYTES).then_some(data)
}
