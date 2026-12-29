// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.38;

import {AccessControl} from "@openzeppelin/contracts/access/AccessControl.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {IImageRegistry} from "./interfaces/IImageRegistry.sol";

/// @title ImageRegistry
/// @notice On-chain registry of encrypted image metadata, owners, and lifecycle state.
/// @dev Stores only IPFS CID, SHA-256 hash of the original file, owner, timestamp, and status.
contract ImageRegistry is IImageRegistry, AccessControl, Pausable {
    /// @notice Role authorized to trigger emergency pause and unpause.
    bytes32 public constant PAUSER_ROLE = keccak256("PAUSER_ROLE");

    /// @notice Maximum allowed byte length of an IPFS CID string.
    uint16 public constant MAX_CID_LENGTH = 128;

    /// @notice Stored metadata for a registered image.
    struct ImageRecord {
        address owner;
        uint64 registeredAt;
        ImageStatus status;
        bytes32 originalHash;
        string cid;
    }

    uint256 private _nextImageId = 1;
    mapping(uint256 => ImageRecord) private _images;

    /// @notice Emitted when a new image is registered in Active status.
    /// @param imageId Assigned sequential image identifier (starting from 1).
    /// @param owner Address that registered the image.
    /// @param originalHash SHA-256 hash of the original unencrypted image.
    /// @param cid IPFS CID of the encrypted image object.
    event ImageRegistered(
        uint256 indexed imageId,
        address indexed owner,
        bytes32 indexed originalHash,
        string cid
    );

    /// @notice Emitted when an image transitions between Active and Suspended.
    /// @param imageId Unique identifier of the image.
    /// @param previousStatus Lifecycle status prior to the transition.
    /// @param newStatus Lifecycle status after the transition.
    /// @param actor Address that initiated the transition.
    event ImageStatusChanged(
        uint256 indexed imageId,
        ImageStatus previousStatus,
        ImageStatus newStatus,
        address indexed actor
    );

    /// @notice Thrown when a zero address is supplied for a required role.
    error InvalidAddress();

    /// @notice Thrown when CID is empty/too long or originalHash is zero.
    error InvalidImageData();

    /// @notice Thrown when querying or mutating a non-existent image identifier.
    /// @param imageId Unregistered image identifier.
    error ImageNotFound(uint256 imageId);

    /// @notice Thrown when a caller other than the image owner attempts a restricted action.
    /// @param imageId Target image identifier.
    /// @param caller Unauthorized caller address.
    error NotOwner(uint256 imageId, address caller);

    /// @notice Thrown when a requested lifecycle transition is not allowed.
    /// @param imageId Target image identifier.
    /// @param currentStatus Current stored status.
    /// @param targetStatus Requested target status.
    error InvalidImageTransition(
        uint256 imageId,
        ImageStatus currentStatus,
        ImageStatus targetStatus
    );

    modifier validImage(uint256 imageId) {
        if (_images[imageId].status == ImageStatus.Unregistered) {
            revert ImageNotFound(imageId);
        }
        _;
    }

    /// @notice Deploys ImageRegistry and assigns administrative and pauser roles.
    /// @param admin Address granted DEFAULT_ADMIN_ROLE.
    /// @param pauser Address granted PAUSER_ROLE.
    constructor(address admin, address pauser) {
        if (admin == address(0) || pauser == address(0)) {
            revert InvalidAddress();
        }
        _grantRole(DEFAULT_ADMIN_ROLE, admin);
        _grantRole(PAUSER_ROLE, pauser);
    }

    /// @notice Registers a new image and transitions it from Unregistered to Active.
    /// @dev Any non-paused account may register; duplicate CIDs or hashes are permitted.
    /// @param cid IPFS CID pointing to the encrypted image object.
    /// @param originalHash SHA-256 hash of the original unencrypted image bytes.
    /// @return imageId Newly assigned sequential identifier starting from 1.
    function registerImage(
        string calldata cid,
        bytes32 originalHash
    ) external whenNotPaused returns (uint256 imageId) {
        uint256 cidLength = bytes(cid).length;
        if (cidLength == 0 || cidLength > MAX_CID_LENGTH || originalHash == bytes32(0)) {
            revert InvalidImageData();
        }

        imageId = _nextImageId;
        _nextImageId = imageId + 1;

        ImageRecord storage record = _images[imageId];
        record.owner = msg.sender;
        record.registeredAt = uint64(block.timestamp);
        record.status = ImageStatus.Active;
        record.originalHash = originalHash;
        record.cid = cid;

        emit ImageRegistered(imageId, msg.sender, originalHash, cid);
    }

    /// @notice Transitions an image from Active to Suspended.
    /// @dev Restricted to the image owner while the registry is not paused.
    /// @param imageId Identifier of the image to suspend.
    function suspendImage(uint256 imageId) external whenNotPaused {
        ImageRecord storage record = _images[imageId];
        ImageStatus currentStatus = record.status;
        if (currentStatus == ImageStatus.Unregistered) {
            revert ImageNotFound(imageId);
        }
        if (record.owner != msg.sender) {
            revert NotOwner(imageId, msg.sender);
        }
        if (currentStatus != ImageStatus.Active) {
            revert InvalidImageTransition(imageId, currentStatus, ImageStatus.Suspended);
        }

        record.status = ImageStatus.Suspended;
        emit ImageStatusChanged(imageId, ImageStatus.Active, ImageStatus.Suspended, msg.sender);
    }

    /// @notice Transitions an image from Suspended back to Active.
    /// @dev Restricted to the image owner while the registry is not paused.
    /// @param imageId Identifier of the image to activate.
    function activateImage(uint256 imageId) external whenNotPaused {
        ImageRecord storage record = _images[imageId];
        ImageStatus currentStatus = record.status;
        if (currentStatus == ImageStatus.Unregistered) {
            revert ImageNotFound(imageId);
        }
        if (record.owner != msg.sender) {
            revert NotOwner(imageId, msg.sender);
        }
        if (currentStatus != ImageStatus.Suspended) {
            revert InvalidImageTransition(imageId, currentStatus, ImageStatus.Active);
        }

        record.status = ImageStatus.Active;
        emit ImageStatusChanged(imageId, ImageStatus.Suspended, ImageStatus.Active, msg.sender);
    }

    /// @notice Returns the full metadata record for a registered image.
    /// @param imageId Identifier of the image.
    /// @return Full ImageRecord stored in the registry.
    function getImage(
        uint256 imageId
    ) external view validImage(imageId) returns (ImageRecord memory) {
        return _images[imageId];
    }

    /// @inheritdoc IImageRegistry
    function ownerOf(uint256 imageId) external view override validImage(imageId) returns (address) {
        return _images[imageId].owner;
    }

    /// @inheritdoc IImageRegistry
    function exists(uint256 imageId) external view override returns (bool) {
        return _images[imageId].status != ImageStatus.Unregistered;
    }

    /// @inheritdoc IImageRegistry
    /// @dev Returns the stored record status unaffected by global emergency pause.
    function getImageStatus(
        uint256 imageId
    ) external view override validImage(imageId) returns (ImageStatus) {
        return _images[imageId].status;
    }

    /// @inheritdoc IImageRegistry
    /// @dev Returns false fail-closed for non-existent, Suspended, or globally paused states.
    function isImageActive(uint256 imageId) external view override returns (bool) {
        return !paused() && _images[imageId].status == ImageStatus.Active;
    }

    /// @notice Returns the total number of images registered so far.
    /// @return Count of registered image records.
    function totalImages() external view returns (uint256) {
        return _nextImageId - 1;
    }

    /// @notice Pauses state-changing image operations in an emergency.
    /// @dev Restricted to PAUSER_ROLE; does not mutate stored individual image statuses.
    function pause() external onlyRole(PAUSER_ROLE) {
        _pause();
    }

    /// @notice Resumes normal registry operations after an emergency pause.
    /// @dev Restricted to PAUSER_ROLE.
    function unpause() external onlyRole(PAUSER_ROLE) {
        _unpause();
    }
}
