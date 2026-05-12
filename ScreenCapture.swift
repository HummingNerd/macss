
import Foundation
import ScreenCaptureKit
import CoreMedia
import CoreVideo

var stream: SCStream?
var globalBuffer: UnsafeMutablePointer<UInt8>?
var globalFrameCounter: UnsafeMutablePointer<UInt64>?
var globalBpr: UnsafeMutablePointer<Int32>?
var globalMaxBufferSize: Int = 0 

class StreamOutput: NSObject, SCStreamOutput {
    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        // High-frequency check: Minimize guard overhead
        guard type == .screen, 
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer),
              let buffer = globalBuffer else { return }

        // Use read-only lock for performance
        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        
        let baseAddress = CVPixelBufferGetBaseAddress(pixelBuffer)
        let bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        let dataSize = bytesPerRow * height

        // Update BPR if needed (usually constant)
        if let bprPtr = globalBpr { bprPtr.pointee = Int32(bytesPerRow) }

        // Core memory copy
        if let baseAddress = baseAddress, dataSize <= globalMaxBufferSize {
            memcpy(buffer, baseAddress, dataSize)
        }

        CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly)

        // Atomic-like counter increment
        globalFrameCounter?.pointee &+= 1
    }
}

let output = StreamOutput()

@_cdecl("init_capture")
public func initCapture(width: UnsafeMutablePointer<Int32>, height: UnsafeMutablePointer<Int32>) -> Int32 {
    let semaphore = DispatchSemaphore(value: 0)
    var success: Int32 = 0
    Task {
        if let content = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true),
           let display = content.displays.first {
            // Correctly identify physical pixel dimensions for Retina
            let mode = CGDisplayCopyDisplayMode(display.displayID)
            width.pointee = Int32(mode?.pixelWidth ?? Int(display.width))
            height.pointee = Int32(mode?.pixelHeight ?? Int(display.height))
            success = 1
        }
        semaphore.signal()
    }
    semaphore.wait()
    return success
}

@_cdecl("start_stream")
public func startStream(
    buffer: UnsafeMutablePointer<UInt8>, 
    counter: UnsafeMutablePointer<UInt64>, 
    bpr: UnsafeMutablePointer<Int32>,
    cropX: Int32, cropY: Int32, cropW: Int32, cropH: Int32,
    maxBufferSize: Int32
) -> Int32 {
    globalBuffer = buffer
    globalFrameCounter = counter
    globalBpr = bpr
    globalMaxBufferSize = Int(maxBufferSize)
    
    let semaphore = DispatchSemaphore(value: 0)
    var success: Int32 = 0

    Task {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first else { 
                semaphore.signal()
                return 
            }

            // Calculate the Scale Factor (Retina vs Logical)
            let logicalW = CGFloat(display.width)
            let physicalW = CGFloat(CGDisplayCopyDisplayMode(display.displayID)?.pixelWidth ?? Int(logicalW))
            let scale = physicalW / logicalW

            let filter = SCContentFilter(display: display, excludingWindows: [])

            let config = SCStreamConfiguration()
            
            // OPTIMIZATION: Set the capture resolution to the physical crop size
            config.width = Int(cropW)
            config.height = Int(cropH)
            
            // CORRECTNESS: Scale the logical source rectangle
            // This ensures we are cropping at the right location on Retina displays
            config.sourceRect = CGRect(
                x: CGFloat(cropX) / scale, 
                y: CGFloat(cropY) / scale, 
                width: CGFloat(cropW) / scale, 
                height: CGFloat(cropH) / scale
            )
            
            // PERFORMANCE: Reduce queue depth for lower latency
            config.queueDepth = 2
            config.pixelFormat = kCVPixelFormatType_32BGRA
            
            // PERFORMANCE: sRGB is faster than Extended Linear for simple display
            config.colorSpaceName = CGColorSpace.sRGB
            
            // PERFORMANCE: Disable extra processing
            config.showsCursor = true

            stream = SCStream(filter: filter, configuration: config, delegate: nil)
            
            // Use a high-priority serial queue
            let queue = DispatchQueue(label: "com.macss.capture", qos: .userInteractive, attributes: .concurrent)
            try stream?.addStreamOutput(output, type: .screen, sampleHandlerQueue: queue)
            
            try await stream?.startCapture()
            success = 1
        } catch {
            print("Stream Error: \(error)")
        }
        semaphore.signal()
    }
    semaphore.wait()
    return success
}

@_cdecl("stop_stream")
public func stopStream() {
    stream?.stopCapture()
    stream = nil
}