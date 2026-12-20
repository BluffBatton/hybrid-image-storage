// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

/// @title Minimal interface for reading image ownership and lifecycle state
/// @notice Used by AccessPayment to avoid circular dependencies with ImageRegistry.
interface IImageRegistry {
    /// @notice On-chain lifecycle status of an image record.
    enum ImageStatus {
        Unregistered,
        Active,
        Suspended
    }

    /// @notice Returns the owner address of a registered image.
    /// @param imageId Unique identifier of the image.
    /// @return owner Address that registered the image.
    function ownerOf(uint256 imageId) external view returns (address owner);

    /// @notice Checks whether an image identifier has been registered.
    /// @param imageId Unique identifier of the image.
    /// @return True if the image exists in the registry.
    function exists(uint256 imageId) external view returns (bool);

    /// @notice Returns the stored lifecycle status of a registered image.
    /// @param imageId Unique identifier of the image.
    /// @return Current ImageStatus stored for the image.
    function getImageStatus(uint256 imageId) external view returns (ImageStatus);

    /// @notice Returns whether an image is currently active and the registry is not paused.
    /// @param imageId Unique identifier of the image.
    /// @return True only if the registry is unpaused and the image status is Active.
    function isImageActive(uint256 imageId) external view returns (bool);
}
