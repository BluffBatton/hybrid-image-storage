import { expect } from "chai";
import type { Contract } from "ethers";
import { network } from "hardhat";

const ImageStatus = {
  Unregistered: 0n,
  Active: 1n,
  Suspended: 2n,
} as const;

const SAMPLE_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";
const SAMPLE_CID_2 = "bafybeihkoviema7g3gxyt6la7vd5ho32ictqbilu3wnlo3rs7ewhnp7lly";

function asSigner(contract: Contract, signer: Parameters<Contract["connect"]>[0]): Contract {
  return contract.connect(signer) as Contract;
}

describe("ImageRegistry", function () {
  let connection: Awaited<ReturnType<typeof network.create>>;

  before(async function () {
    connection = await network.create();
  });

  async function deployImageRegistryFixture() {
    const { ethers } = connection;
    const [deployer, admin, pauser, owner, otherUser] = await ethers.getSigners();
    const registry = await ethers.deployContract("ImageRegistry", [
      admin.address,
      pauser.address,
    ]);
    const sampleHash = ethers.sha256(ethers.toUtf8Bytes("original-image-bytes-1"));
    const sampleHash2 = ethers.sha256(ethers.toUtf8Bytes("original-image-bytes-2"));

    return {
      ethers,
      registry,
      deployer,
      admin,
      pauser,
      owner,
      otherUser,
      sampleHash,
      sampleHash2,
    };
  }

  async function deployWithRegisteredImageFixture() {
    const base = await deployImageRegistryFixture();
    await asSigner(base.registry, base.owner).registerImage(SAMPLE_CID, base.sampleHash);
    return { ...base, imageId: 1n };
  }

  describe("Deployment and roles (IR-01, IR-02)", function () {
    it("IR-01: assigns DEFAULT_ADMIN_ROLE and PAUSER_ROLE and starts with zero images", async function () {
      const { registry, deployer, admin, pauser } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      const defaultAdminRole = await registry.DEFAULT_ADMIN_ROLE();
      const pauserRole = await registry.PAUSER_ROLE();

      expect(await registry.hasRole(defaultAdminRole, admin.address)).to.equal(true);
      expect(await registry.hasRole(pauserRole, pauser.address)).to.equal(true);
      expect(await registry.hasRole(pauserRole, admin.address)).to.equal(false);
      expect(await registry.hasRole(defaultAdminRole, pauser.address)).to.equal(false);
      expect(await registry.hasRole(defaultAdminRole, deployer.address)).to.equal(false);
      expect(await registry.totalImages()).to.equal(0n);
      expect(await registry.paused()).to.equal(false);
    });

    it("IR-02: reverts with InvalidAddress when admin or pauser is the zero address", async function () {
      const { ethers, registry, admin, pauser } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      await expect(
        ethers.deployContract("ImageRegistry", [ethers.ZeroAddress, pauser.address]),
      ).to.be.revertedWithCustomError(registry, "InvalidAddress");

      await expect(
        ethers.deployContract("ImageRegistry", [admin.address, ethers.ZeroAddress]),
      ).to.be.revertedWithCustomError(registry, "InvalidAddress");

      await expect(
        ethers.deployContract("ImageRegistry", [ethers.ZeroAddress, ethers.ZeroAddress]),
      ).to.be.revertedWithCustomError(registry, "InvalidAddress");
    });
  });

  describe("Image registration and metadata (IR-03, IR-04, IR-05, IR-06)", function () {
    it("IR-03: registers an image directly into Active status, stores metadata, and emits ImageRegistered", async function () {
      const { registry, owner, sampleHash } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      const tx = await asSigner(registry, owner).registerImage(SAMPLE_CID, sampleHash);
      const receipt = await tx.wait();
      const block = await connection.ethers.provider.getBlock(receipt!.blockNumber);

      await expect(tx)
        .to.emit(registry, "ImageRegistered")
        .withArgs(1n, owner.address, sampleHash, SAMPLE_CID);

      const record = await registry.getImage(1n);
      expect(record.owner).to.equal(owner.address);
      expect(record.registeredAt).to.equal(BigInt(block!.timestamp));
      expect(record.status).to.equal(ImageStatus.Active);
      expect(record.originalHash).to.equal(sampleHash);
      expect(record.cid).to.equal(SAMPLE_CID);

      expect(await registry.ownerOf(1n)).to.equal(owner.address);
      expect(await registry.exists(1n)).to.equal(true);
      expect(await registry.getImageStatus(1n)).to.equal(ImageStatus.Active);
      expect(await registry.isImageActive(1n)).to.equal(true);
      expect(await registry.totalImages()).to.equal(1n);
    });

    it("IR-04: assigns sequential IDs across different owners and allows repeated CID/hash registrations", async function () {
      const { registry, owner, otherUser, sampleHash, sampleHash2 } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      await expect(asSigner(registry, owner).registerImage(SAMPLE_CID, sampleHash))
        .to.emit(registry, "ImageRegistered")
        .withArgs(1n, owner.address, sampleHash, SAMPLE_CID);

      await expect(asSigner(registry, otherUser).registerImage(SAMPLE_CID_2, sampleHash2))
        .to.emit(registry, "ImageRegistered")
        .withArgs(2n, otherUser.address, sampleHash2, SAMPLE_CID_2);

      // Re-registering the same CID and originalHash is permitted by specification
      await expect(asSigner(registry, otherUser).registerImage(SAMPLE_CID, sampleHash))
        .to.emit(registry, "ImageRegistered")
        .withArgs(3n, otherUser.address, sampleHash, SAMPLE_CID);

      expect(await registry.totalImages()).to.equal(3n);
      expect(await registry.ownerOf(1n)).to.equal(owner.address);
      expect(await registry.ownerOf(2n)).to.equal(otherUser.address);
      expect(await registry.ownerOf(3n)).to.equal(otherUser.address);
    });

    it("IR-05: rejects empty CID, CID longer than MAX_CID_LENGTH, or zero originalHash without changing state", async function () {
      const { ethers, registry, owner, sampleHash } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      const maxCidLength = Number(await registry.MAX_CID_LENGTH());
      const exactMaxCid = "a".repeat(maxCidLength);
      const tooLongCid = "a".repeat(maxCidLength + 1);

      await expect(
        asSigner(registry, owner).registerImage("", sampleHash),
      ).to.be.revertedWithCustomError(registry, "InvalidImageData");

      await expect(
        asSigner(registry, owner).registerImage(tooLongCid, sampleHash),
      ).to.be.revertedWithCustomError(registry, "InvalidImageData");

      await expect(
        asSigner(registry, owner).registerImage(SAMPLE_CID, ethers.ZeroHash),
      ).to.be.revertedWithCustomError(registry, "InvalidImageData");

      expect(await registry.totalImages()).to.equal(0n);

      // Boundary check: CID of exact MAX_CID_LENGTH is accepted
      await expect(asSigner(registry, owner).registerImage(exactMaxCid, sampleHash))
        .to.emit(registry, "ImageRegistered")
        .withArgs(1n, owner.address, sampleHash, exactMaxCid);
      expect(await registry.totalImages()).to.equal(1n);
    });

    it("IR-06: handles non-existent (Unregistered) image IDs consistently across view functions", async function () {
      const { registry } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      for (const missingId of [0n, 1n, 999n]) {
        expect(await registry.exists(missingId)).to.equal(false);
        expect(await registry.isImageActive(missingId)).to.equal(false);

        await expect(registry.getImage(missingId))
          .to.be.revertedWithCustomError(registry, "ImageNotFound")
          .withArgs(missingId);

        await expect(registry.ownerOf(missingId))
          .to.be.revertedWithCustomError(registry, "ImageNotFound")
          .withArgs(missingId);

        await expect(registry.getImageStatus(missingId))
          .to.be.revertedWithCustomError(registry, "ImageNotFound")
          .withArgs(missingId);
      }
    });
  });

  describe("Finite state machine and ownership checks (IR-07..IR-10, IR-13)", function () {
    it("IR-07: allows the owner to transition Active -> Suspended and emits ImageStatusChanged", async function () {
      const { registry, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      await expect(asSigner(registry, owner).suspendImage(imageId))
        .to.emit(registry, "ImageStatusChanged")
        .withArgs(imageId, ImageStatus.Active, ImageStatus.Suspended, owner.address);

      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Suspended);
      expect(await registry.isImageActive(imageId)).to.equal(false);
      expect(await registry.exists(imageId)).to.equal(true);
    });

    it("IR-08: allows the owner to transition Suspended -> Active and emits ImageStatusChanged", async function () {
      const { registry, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      await asSigner(registry, owner).suspendImage(imageId);

      await expect(asSigner(registry, owner).activateImage(imageId))
        .to.emit(registry, "ImageStatusChanged")
        .withArgs(imageId, ImageStatus.Suspended, ImageStatus.Active, owner.address);

      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Active);
      expect(await registry.isImageActive(imageId)).to.equal(true);
    });

    it("IR-09: rejects suspendImage and activateImage from non-owners (including admin and pauser)", async function () {
      const { registry, admin, pauser, owner, otherUser, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      for (const unauthorized of [otherUser, admin, pauser]) {
        await expect(asSigner(registry, unauthorized).suspendImage(imageId))
          .to.be.revertedWithCustomError(registry, "NotOwner")
          .withArgs(imageId, unauthorized.address);
      }
      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Active);

      await asSigner(registry, owner).suspendImage(imageId);

      for (const unauthorized of [otherUser, admin, pauser]) {
        await expect(asSigner(registry, unauthorized).activateImage(imageId))
          .to.be.revertedWithCustomError(registry, "NotOwner")
          .withArgs(imageId, unauthorized.address);
      }
      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Suspended);
    });

    it("IR-10: rejects invalid transitions (Active -> Active, Suspended -> Suspended, Unregistered)", async function () {
      const { registry, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      await expect(asSigner(registry, owner).activateImage(imageId))
        .to.be.revertedWithCustomError(registry, "InvalidImageTransition")
        .withArgs(imageId, ImageStatus.Active, ImageStatus.Active);
      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Active);

      await asSigner(registry, owner).suspendImage(imageId);

      await expect(asSigner(registry, owner).suspendImage(imageId))
        .to.be.revertedWithCustomError(registry, "InvalidImageTransition")
        .withArgs(imageId, ImageStatus.Suspended, ImageStatus.Suspended);
      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Suspended);

      await expect(asSigner(registry, owner).suspendImage(999n))
        .to.be.revertedWithCustomError(registry, "ImageNotFound")
        .withArgs(999n);

      await expect(asSigner(registry, owner).activateImage(0n))
        .to.be.revertedWithCustomError(registry, "ImageNotFound")
        .withArgs(0n);
    });

    it("IR-13: preserves immutable metadata across repeated Active <-> Suspended transitions", async function () {
      const { registry, owner, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      const before = await registry.getImage(imageId);

      await asSigner(registry, owner).suspendImage(imageId);
      await asSigner(registry, owner).activateImage(imageId);
      await asSigner(registry, owner).suspendImage(imageId);

      const after = await registry.getImage(imageId);
      expect(after.owner).to.equal(before.owner);
      expect(after.registeredAt).to.equal(before.registeredAt);
      expect(after.originalHash).to.equal(before.originalHash);
      expect(after.cid).to.equal(before.cid);
      expect(after.status).to.equal(ImageStatus.Suspended);
    });
  });

  describe("Emergency pause and role administration (IR-11, IR-12, IR-14)", function () {
    it("IR-11: pauses mutating functions, preserves stored status, returns false from isImageActive, and resumes on unpause", async function () {
      const { registry, admin, pauser, owner, otherUser, sampleHash2, imageId } =
        await connection.networkHelpers.loadFixture(deployWithRegisteredImageFixture);

      // Register a second image and suspend it before global pause
      await asSigner(registry, owner).registerImage(SAMPLE_CID_2, sampleHash2);
      const suspendedId = 2n;
      await asSigner(registry, owner).suspendImage(suspendedId);

      await expect(asSigner(registry, pauser).pause())
        .to.emit(registry, "Paused")
        .withArgs(pauser.address);
      expect(await registry.paused()).to.equal(true);

      // Mutating business functions are blocked during pause
      await expect(
        asSigner(registry, otherUser).registerImage(SAMPLE_CID, sampleHash2),
      ).to.be.revertedWithCustomError(registry, "EnforcedPause");
      await expect(
        asSigner(registry, owner).suspendImage(imageId),
      ).to.be.revertedWithCustomError(registry, "EnforcedPause");
      await expect(
        asSigner(registry, owner).activateImage(suspendedId),
      ).to.be.revertedWithCustomError(registry, "EnforcedPause");

      // Stored individual statuses and metadata remain readable and untouched
      expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Active);
      expect(await registry.getImageStatus(suspendedId)).to.equal(ImageStatus.Suspended);
      expect((await registry.getImage(imageId)).cid).to.equal(SAMPLE_CID);
      expect(await registry.ownerOf(imageId)).to.equal(owner.address);
      expect(await registry.exists(imageId)).to.equal(true);
      expect(await registry.totalImages()).to.equal(2n);

      // Fail-closed active check returns false while paused
      expect(await registry.isImageActive(imageId)).to.equal(false);
      expect(await registry.isImageActive(suspendedId)).to.equal(false);

      // Role administration remains operational during pause
      const pauserRole = await registry.PAUSER_ROLE();
      await expect(asSigner(registry, admin).grantRole(pauserRole, otherUser.address))
        .to.emit(registry, "RoleGranted")
        .withArgs(pauserRole, otherUser.address, admin.address);

      // Newly granted pauser can unpause and restore operations
      await expect(asSigner(registry, otherUser).unpause())
        .to.emit(registry, "Unpaused")
        .withArgs(otherUser.address);
      expect(await registry.paused()).to.equal(false);

      expect(await registry.isImageActive(imageId)).to.equal(true);
      expect(await registry.isImageActive(suspendedId)).to.equal(false);

      await expect(asSigner(registry, owner).activateImage(suspendedId))
        .to.emit(registry, "ImageStatusChanged")
        .withArgs(suspendedId, ImageStatus.Suspended, ImageStatus.Active, owner.address);
    });

    it("IR-12: rejects pause and unpause from accounts without PAUSER_ROLE", async function () {
      const { registry, admin, pauser, owner, otherUser } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      const pauserRole = await registry.PAUSER_ROLE();

      for (const unauthorized of [admin, owner, otherUser]) {
        await expect(asSigner(registry, unauthorized).pause())
          .to.be.revertedWithCustomError(registry, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }
      expect(await registry.paused()).to.equal(false);

      await asSigner(registry, pauser).pause();

      for (const unauthorized of [admin, owner, otherUser]) {
        await expect(asSigner(registry, unauthorized).unpause())
          .to.be.revertedWithCustomError(registry, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }
      expect(await registry.paused()).to.equal(true);
    });

    it("IR-14: revokes PAUSER_ROLE via DEFAULT_ADMIN_ROLE and blocks revoked pauser and non-admin role changes", async function () {
      const { registry, admin, pauser, otherUser } =
        await connection.networkHelpers.loadFixture(deployImageRegistryFixture);

      const defaultAdminRole = await registry.DEFAULT_ADMIN_ROLE();
      const pauserRole = await registry.PAUSER_ROLE();

      await expect(asSigner(registry, otherUser).grantRole(pauserRole, otherUser.address))
        .to.be.revertedWithCustomError(registry, "AccessControlUnauthorizedAccount")
        .withArgs(otherUser.address, defaultAdminRole);

      await expect(asSigner(registry, admin).revokeRole(pauserRole, pauser.address))
        .to.emit(registry, "RoleRevoked")
        .withArgs(pauserRole, pauser.address, admin.address);

      await expect(asSigner(registry, pauser).pause())
        .to.be.revertedWithCustomError(registry, "AccessControlUnauthorizedAccount")
        .withArgs(pauser.address, pauserRole);
    });
  });
});
